"""Local H08 reconciliation with real gateway sessions, station commands and restart."""

import json
import os
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidSignature

from core.common import Problem, now, utc
from pilot import trial
from pilot.persist_service import Repository, locked
from pilot.verify_report import verify
from tests.continuity_flow import create, receiving
from tests.identity_floor import NEW, RC, SHIP, command, get, issue, post, scan, status, wait_recording
from tests.identity_gateway import amend, login, new_client
from tests.storage_service import order, users
from tests.switch_flow import STATE as ROLLOUT
from tests.switch_flow import act as change
from tests.test_service import key
from tests.test_service import order as sample

STATE = "/trial/state"
ACTION = "/trial/actions"
WHY = "对照工位排班及限量试点记录"
PARCEL = "/edge/v1/scans"
ORDER = "O-2601"


def plan(**kwargs):
    start = now() - timedelta(minutes=1)
    return (
        dict(
            station=SHIP,
            primary="sender1",
            backup="backup8",
            reviewers=["service1"],
            orders=[ORDER],
            limit=1,
            start=utc(start),
            end=utc(start + timedelta(hours=3)),
            minutes=6,
            reserve=20,
        )
        | kwargs
    )


def act(client, state, op, code=200, **fields):
    if op != "create":
        fields.setdefault("id", state["batches"][0]["id"])
    if op != "report":
        fields.setdefault("reason", WHY)
    return post(client, ACTION, dict(action=op, revision=state["revision"], **fields), code)


@contextmanager
def crew(home):
    with (
        Repository(home).live() as env,
        users(env) as (admin, second, service, sender),
        ExitStack() as stack,
    ):

        def person(name, role):
            if name not in {r["username"] for r in env.accounts.directory()}:
                return stack.enter_context(create(admin, name, role))
            c = stack.enter_context(new_client(str(admin.base_url).rstrip("/")))
            login(c, name, NEW)
            return c

        boss = person("manager8", "SUPERVISOR")
        peer = person("approver8", "SUPERVISOR")
        backup = person("backup8", "PACKER")
        backup.headers["X-Station"] = SHIP
        yield env, admin, service, boss, peer, sender, backup


def publish(packet, pin):
    if folder := os.environ.get("TRIAL_REPORT"):
        target = Path(folder) / "flow"
        target.mkdir(parents=True, exist_ok=True)
        for name, data in [("closed", packet), ("pin", dict(fingerprint=pin))]:
            (target / (name + ".json")).write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf8")


def test_h08_admitted_order_handoff_receipt_and_restart(tmp_path):
    with locked(tmp_path):
        with crew(tmp_path) as (env, admin, service, boss, peer, h, backup):
            order(service)
            extra = sample("-TRIAL", tracking="OUT-0802")
            post(service, "/v1/orders/events", extra)
            early = issue(h)["shift_ticket_id"]
            assert admin.get(STATE).status_code == service.get(STATE).status_code == 403
            st = get(boss, STATE)
            assert not st["controlled"] and set(st["orders"]) == {ORDER, extra["order_id"]}
            assert act(boss, st, "create", 422, **plan(orders=["O-MISSING"]))["code"] == "TRIAL_ORDERS"
            low = act(boss, st, "create", **plan(minutes=120, reserve=80))
            assert low["batches"][0]["capacity"] == 0
            assert act(peer, low, "approve", 409)["code"] == "TRIAL_CAPACITY"
            rejected = act(peer, low, "reject")
            assert rejected["batches"][0]["status"] == "REJECTED"
            p = act(boss, rejected, "create", **plan(orders=st["orders"], limit=2))
            assert act(peer, p, "create", 409, **plan())["code"] == "TRIAL_CONFLICT"
            assert act(boss, p, "approve", 403)["code"] == "TRIAL_ACTOR"
            assert act(peer, rejected, "cancel", 409)["code"] == "TRIAL_STALE"
            authorized = act(peer, p, "approve")
            assert authorized["controlled"] == [SHIP] and authorized["lanes"][RC]["allowed"]
            assert post(h, "/v1/shifts", env.shift_body(SHIP), 409)["code"] == "TRIAL_SHIFT"
            assert act(backup, authorized, "checkin", 403)["code"] == "TRIAL_ACTOR"
            active = act(h, authorized, "checkin")
            assert active["lanes"][SHIP]["allowed"]
            assert not active["orders"] and not active["events"] and not active["people"]
            assert ORDER not in str(active) and WHY not in str(active)
            assert scan(h, early, "H08-OLD", code=409)["code"] == "TRIAL_TICKET"
            ticket = issue(h)["shift_ticket_id"]
            assert scan(h, ticket, "H08-OUT", "OUT-9999", 403)["code"] == "TRIAL_SCOPE"
            request = dict(
                command_id=key(),
                station_version=status(h)["station_version"],
                shift_ticket_id=ticket,
                scan_value="OUT-0081",
                source="GUN",
                purpose="SHIPMENT",
                unreadable_reason=None,
                local_ticket_id="H08-ONE",
            )
            accepted = post(h, PARCEL, request, 202)
            sid = wait_recording(h, accepted["session_id"])
            assert post(h, PARCEL, request, 202)["session_id"] == sid
            assert get(boss, STATE)["batches"][0]["used"] == 1
            assert act(boss, active, "handover", 409)["code"] == "TRIAL_BUSY"
            stopped = act(boss, active, "pause")
            assert act(boss, stopped, "resume", 403)["code"] == "TRIAL_ACTOR"
            assert scan(h, ticket, "H08-STOP", "OUT-0802", 409)["code"] == "TRIAL_PAUSED"
            tare = dict(packaging_g=180, ice_g=300, other_tare_g=0)
            post(h, f"/lab/device?station={SHIP}&sid={sid}&action=standard", tare)
            command(h, sid, ticket, "SET_TARE", **tare, tare_record_id=key())
            command(h, sid, ticket, "SEAL", weight_version=2, seal_ref="H08-SEAL")
            archive = "/lab/archive?station=" + SHIP
            item = get(h, archive)["rows"][0]
            post(h, "/lab/archive/" + item["id"] + "?station=" + SHIP, {})
            original = get(h, archive)["rows"][0]
            assert original["verified"] and original["receipt"]
            live = act(peer, stopped, "resume")
            hand = act(boss, live, "handover")
            assert hand["batches"][0]["status"] == "HANDOVER"
            assert act(h, hand, "takeover", 403)["code"] == "TRIAL_ACTOR"
            assert post(h, "/v1/shifts", env.shift_body(SHIP), 409)["code"] == "TRIAL_SHIFT"
            assert act(boss, hand, "pause")["batches"][0]["status"] == "PAUSED"
        with crew(tmp_path) as (env, admin, service, boss, peer, h, backup):
            st = get(boss, STATE)
            assert st["batches"][0]["status"] == "PAUSED"
            hand = act(peer, st, "resume")
            assert hand["batches"][0]["status"] == "HANDOVER"
            waiting = act(boss, hand, "withdraw")
            assert waiting["batches"][0]["status"] == "APPROVED"
            assert post(h, "/v1/shifts", env.shift_body(SHIP), 409)["code"] == "TRIAL_SHIFT"
            active = act(h, waiting, "checkin")
            pending = act(boss, active, "handover")
            cover = act(backup, pending, "takeover")
            assert cover["batches"][0]["operator"] == "backup8"
            assert post(h, "/v1/shifts", env.shift_body(SHIP), 403)["code"] == "TRIAL_ACTOR"
            ticket = issue(backup)["shift_ticket_id"]
            second = scan(backup, ticket, "H08-TWO", "OUT-0802")
            sid = wait_recording(backup, second["session_id"])
            command(backup, sid, ticket, "ABORT", reason="实物转人工处理")
            assert scan(backup, ticket, "H08-THREE", code=409)["code"] == "TRIAL_LIMIT"
            assert get(h, archive)["rows"][0]["receipt"] == original["receipt"]
            closed = act(boss, cover, "close")
            row = closed["batches"][0]
            assert row["used"] == 2 and row["remaining"] == 0 and row["status"] == "CLOSED"
            assert row["metrics"]["arrived"] == row["metrics"]["pending"] == 1
            assert act(backup, closed, "report", 403)["code"] == "TRIAL_ACTOR"
            pkt = act(peer, closed, "report")
            assert verify(pkt, closed["fingerprint"]) == pkt["sha256"]
            assert ORDER not in str(pkt) and "OUT-0081" not in str(pkt)
            publish(pkt, closed["fingerprint"])
            broken = deepcopy(pkt)
            broken["report"]["batch"]["limit"] = 99
            with pytest.raises((InvalidSignature, Problem)):
                verify(broken, closed["fingerprint"])
            assert post(backup, "/v1/shifts", env.shift_body(SHIP), 409)["code"] == "TRIAL_WINDOW"
        with crew(tmp_path) as (env, admin, service, boss, peer, h, backup):
            reopened = get(boss, STATE)
            assert reopened["controlled"] == [SHIP]
            assert reopened["batches"][0]["used"] == 2
            assert act(boss, reopened, "report")["report"]["events"] == pkt["report"]["events"]
            assert not get(h, STATE)["lanes"][SHIP]["allowed"]


def test_h08_permit_identity_capacity_and_switch_interlocks(tmp_path):
    with locked(tmp_path), crew(tmp_path) as (env, a, s, boss, peer, h, backup):
        order(s)
        init = get(boss, STATE)
        pending = act(boss, init, "create", **plan())
        paused = change(a, get(a, ROLLOUT), "pause", scope=SHIP)
        assert act(peer, pending, "approve", 409)["code"] == "TRIAL_PROTECTED"
        change(a, paused, "resume", scope=SHIP)
        approved = act(peer, pending, "approve")
        live = act(h, approved, "checkin")
        ticket = issue(h)["shift_ticket_id"]
        amend(a, "sender1", enabled=False)
        assert h.get(STATE).status_code == 401
        assert "TRIAL_PEOPLE" in get(peer, STATE)["batches"][0]["blockers"]
        hand = act(peer, live, "handover")
        cover = act(backup, hand, "takeover")
        assert cover["lanes"][SHIP]["allowed"]
        current = issue(backup)["shift_ticket_id"]
        assert current != ticket
        amend(a, "service1", enabled=False)
        assert scan(backup, current, "H08-REVOKED", code=409)["code"] == "TRIAL_PEOPLE"
        closed = act(boss, cover, "close")
        assert closed["batches"][0]["used"] == 0


def test_h08_return_station_expiry_at_cutoff_and_scope(tmp_path, monkeypatch):
    with (
        locked(tmp_path),
        crew(tmp_path) as (env, admin, service, boss, peer, sender, _backup),
        create(admin, "rcmain8", "RECEIVER") as receiver,
        create(admin, "rcbackup8", "RECEIVER") as reserve,
    ):
        order(service)
        receiver.headers["X-Station"] = reserve.headers["X-Station"] = RC
        duty = plan(station=RC, primary="rcmain8", backup="rcbackup8")
        st = get(boss, STATE)
        assert act(receiver, st, "create", 403, **duty)["code"] == "TRIAL_ACTOR"
        assert act(boss, st, "create", 422, bypass=True, **duty)["code"] == "TRIAL_FIELD"
        pending = act(boss, st, "create", **duty)
        ok = act(peer, pending, "approve")
        assert ok["controlled"] == [RC] and issue(sender)["actor_id"] == "sender1"
        assert get(sender, STATE)["batches"] == []
        assert act(sender, ok, "checkin", 403)["code"] == "TRIAL_ACTOR"
        live = act(receiver, ok, "checkin")
        assert post(reserve, "/v1/shifts", env.shift_body(RC), 403)["code"] == "TRIAL_ACTOR"
        ticket = issue(receiver)["shift_ticket_id"]
        with monkeypatch.context() as m:
            m.setattr(trial, "now", lambda: datetime.fromisoformat(duty["end"]))
            assert get(receiver, STATE)["batches"][0]["expired"]
            assert post(receiver, "/v1/shifts", env.shift_body(RC), 409)["code"] == "TRIAL_WINDOW"
            assert scan(receiver, ticket, "H08-LATE", code=409)["code"] == "TRIAL_WINDOW"
            assert get(boss, STATE)["batches"][0]["used"] == 0
        assert receiving(receiver)
        closed = act(boss, live, "close")
        assert closed["batches"][0]["used"] == 1
        assert issue(sender)["actor_id"] == "sender1"
        packet = act(peer, closed, "report")
        assert verify(packet, closed["fingerprint"]) == packet["sha256"]

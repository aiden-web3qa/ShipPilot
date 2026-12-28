"""Real gateway, encrypted repository, two supervisors, mock station inventory."""

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from pilot.persist_service import locked
from tests.identity_floor import get, post
from tests.identity_gateway import amend, new_client
from tests.trial_flow import crew

STATE = "/fleet/state"
ACTION = "/fleet/actions"
WHY = "已逐件核对演练现场与试验编号"


def message(state, action, **values):
    return dict(id=uuid4().hex, revision=state["revision"], action=action, **values)


def go(client, state, action, **values):
    return post(client, ACTION, message(state, action, **values))


def check_sites(state):
    assert state["simulated"] and not state["production_open"] and not state["field_signed"]
    assert state["version"] == "fleet/1" and state["warehouse"] == "WH1"
    assert len(state["stations"]) == 4 and not state["alerts"], state
    assert all(s["ready"] and not s["busy"] and s["owner"] for s in state["stations"]), state
    assert not set(state).intersection({"commands", "archive", "signals", "seen", "generation"})


def test_fleet_gateway_isolation_retries_claim_and_transfer(tmp_path):
    with locked(tmp_path), crew(tmp_path) as (env, admin, service, boss, peer, sender, _backup):
        env.supervisor.simulated_usage = 60
        assert "fleet" not in env.repo.data and not env.repo.fleet_timer
        with new_client(str(admin.base_url).rstrip("/")) as anonymous:
            assert anonymous.get(STATE).status_code == 401
        for forbidden in (admin, sender, service):
            assert forbidden.get(STATE).status_code == 403
            assert post(forbidden, ACTION, {}, 403)["code"] == "ACCESS_DENIED"
        assert "fleet" not in env.repo.data
        assert boss.get(STATE + "?warehouse=OTHER").status_code == 422
        assert boss.get(ACTION).status_code == 422
        assert boss.post(STATE, json={}).status_code == 422
        assert boss.get(STATE, headers={"X-User": "approver8"}).status_code == 401
        assert boss.get(STATE, headers={"Origin": "https://invalid.invalid"}).status_code == 403
        assert (
            boss.post(
                ACTION, content='{"id":"a","id":"b"}', headers={"Content-Type": "application/json"}
            ).status_code
            == 422
        )
        state = get(boss, STATE)
        check_sites(state)
        before = env.repo.data["epoch"]
        assert env.repo.fleet_timer.is_alive()
        command = message(state, "assign", station="ST-03", parcel="SIM-CASE-001")
        state = post(boss, ACTION, command)
        job = state["jobs"][0]["id"]
        assert post(boss, ACTION, command)["replayed"]
        assert post(peer, ACTION, command, 409)["code"] == "FLEET_CONFLICT"
        assert post(boss, ACTION, dict(command, parcel="SIM-002"), 409)["code"] == "FLEET_CONFLICT"
        assert post(peer, ACTION, dict(command, id=uuid4().hex), 409)["code"] == "FLEET_STALE"
        state = go(boss, state, "start", job=job)
        state = go(peer, state, "scenario", station="ST-03", scenario="CAMERA")
        assert state["jobs"][0]["stage"] == "HOLD"
        alert = state["alerts"][0]["id"]
        state = go(peer, state, "claim", alert=alert)
        assert (
            post(peer, ACTION, message(state, "close", alert=alert, reason=WHY), 409)["code"]
            == "FLEET_ALERT"
        )
        assert (
            post(boss, ACTION, message(state, "transfer", job=job, station="ST-04", reason=WHY), 409)[
                "code"
            ]
            == "FLEET_STAGE"
        )
        state = go(boss, state, "review", job=job, reason=WHY)
        state = go(boss, state, "transfer", job=job, station="ST-04", reason=WHY)
        state = go(boss, state, "scenario", station="ST-03", scenario="NORMAL")
        assert state["alerts"][0]["cleared"]
        assert (
            post(boss, ACTION, message(state, "close", alert=alert, reason=WHY), 403)["code"]
            == "FLEET_OWNER"
        )
        state = go(peer, state, "close", alert=alert, reason=WHY)
        state = go(boss, state, "start", job=job)
        state = go(boss, state, "finish", job=job)
        assert state["jobs"][0]["station"] == "ST-04" and state["jobs"][0]["stage"] == "DONE"
        assert state["alerts"][0]["closed"] and len(state["alerts"]) == 1
        assert post(boss, ACTION, command)["jobs"] == state["jobs"]
        assert env.repo.data["epoch"] == before and not env.repo.data.get("trials")
        assert b"SIM-CASE-001" not in env.repo.control.read_bytes()
        if root := os.getenv("FLEET_REPORT"):
            out = Path(root)
            out.mkdir(exist_ok=True, parents=True)
            (out / "handoff.json").write_text(
                json.dumps(state, indent=2, ensure_ascii=False) + "\n", "utf8"
            )
        amend(admin, "manager8", enabled=False)
        assert boss.get(STATE).status_code in (401, 403)
        assert get(peer, STATE)["jobs"] == state["jobs"]


def test_fleet_browserless_alarm_and_local_signal_recovery(tmp_path):
    with locked(tmp_path), crew(tmp_path) as (env, _a, _s, boss, peer, _h, _b):
        env.supervisor.simulated_usage = 60
        state = get(boss, STATE)
        check_sites(state)
        # No frontend refresh, no synthetic /fleet command. Watch the real simulator change.
        with env.freeze:
            env.supervisor.offline.add("RC-02")
        until = time.monotonic() + 18
        while time.monotonic() < until:
            with env.freeze:
                flagged = any(
                    a["station"] == "RC-02" and a["code"] == "DEVICE"
                    for a in env.repo.data["fleet"]["board"]["alerts"]
                )
            if flagged:
                break
            time.sleep(0.2)
        assert flagged
        state = get(boss, STATE)
        assert state["stations"][0]["ready"] and not state["stations"][2]["ready"]
        assert state["stations"][2]["standby"] == "RC-03"
        alert = state["alerts"][0]["id"]
        state = go(peer, state, "claim", alert=alert)
        state = go(peer, state, "scenario", station="RC-02", scenario="NORMAL")
        assert not state["alerts"][0]["cleared"]
        with env.freeze:
            env.supervisor.offline.remove("RC-02")
        state = get(peer, STATE)
        assert state["alerts"][0]["cleared"] and not state["stations"][2]["ready"]
        state = go(peer, state, "close", alert=alert, reason=WHY)
        assert state["stations"][2]["ready"]
        assert env.repo.fleet_timer.is_alive()
    assert not env.repo.fleet_timer.is_alive()


def test_fleet_same_parcel_race_and_cross_boot_hold(tmp_path):
    with locked(tmp_path):
        with crew(tmp_path) as (env, _a, _s, boss, peer, _h, _b):
            env.supervisor.simulated_usage = 60
            state = get(boss, STATE)
            check_sites(state)
            with ThreadPoolExecutor(max_workers=2) as pool:
                jobs = [
                    pool.submit(
                        h.post, ACTION, json=message(state, "assign", station=station, parcel="SIM-RACE-7")
                    )
                    for h, station in ((boss, "RC-02"), (peer, "RC-03"))
                ]
                results = [j.result(timeout=45) for j in jobs]
            assert sorted(r.status_code for r in results) == [200, 409]
            state = get(boss, STATE)
            assert len(state["jobs"]) == 1
            job = state["jobs"][0]["id"]
            start = message(state, "start", job=job)
            state = post(boss, ACTION, start)
            assert state["jobs"][0]["stage"] == "CAPTURING"
            old = env.repo.fleet_timer
        assert not old.is_alive()
        with crew(tmp_path) as (env, _a, _s, boss, _p, _h, _b):
            env.supervisor.simulated_usage = 60
            assert env.repo.fleet_timer is not old
            state = post(boss, ACTION, start)
            assert state["replayed"] and len(state["jobs"]) == 1
            assert state["jobs"][0]["stage"] == "HOLD"
            assert any(a["code"] == "OFFLINE" for a in state["alerts"])
            assert post(boss, ACTION, message(state, "finish", job=job), 409)["code"] == "FLEET_STAGE"
            state = go(boss, state, "review", reason=WHY, job=job)
            assert state["jobs"][0]["stage"] == "ASSIGNED"

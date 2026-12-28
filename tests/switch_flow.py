"""The authenticated product boundary, real worker signoff and durable local archives."""

import json
import os
import time
from pathlib import Path

from pilot.persist_service import Repository, locked
from pilot.switch_runtime import defaults
from pilot.verify_report import verify
from tests.continuity_flow import create, receiving
from tests.identity_floor import RC, SHIP, command, get, issue, post, recording
from tests.storage_service import action, order, users
from tests.test_service import key

STATE = "/switch/state"
OP = "/switch/actions"
WHY = "核对工位待传和签收完整性"
NEXT = dict.fromkeys(defaults(), "v2")


def act(client, state, op, code=200, **fields):
    if op != "report":
        fields.setdefault("reason", WHY)
    return post(client, OP, dict(action=op, revision=state["revision"], **fields), code)


def save(name, obj):
    if root := os.getenv("SWITCH_REPORT"):
        path = Path(root) / "flow"
        path.mkdir(parents=True, exist_ok=True)
        (path / (name + ".json")).write_text(json.dumps(obj, ensure_ascii=False, indent=2), "utf8")


def report(a, st, name):
    pkt = act(a, st, "report", id=st["last"]["id"])
    assert verify(pkt, st["fingerprint"]) == pkt["sha256"]
    assert not pkt["report"]["production_open"] and not pkt["report"]["field_signed"]
    assert "OUT-0081" not in str(pkt) and "IN-9016" not in str(pkt)
    save(name, pkt)
    return pkt["report"]


def test_h07_live_recording_stop_preserve_upgrade_new_receipt_and_rollback(tmp_path):
    home = tmp_path / "在途验证"
    with locked(home):
        repo = Repository(home)
        with repo.live() as env, users(env) as (a, b, h, s):
            order(h)
            st = get(a, STATE)
            assert st["active"] == defaults() and not st["isolated"] and not st["blockers"], st
            save("pin", dict(fingerprint=st["fingerprint"]))
            generation = repo.data["active"]
            tid = issue(s)["shift_ticket_id"]
            sid = recording(s, tid, "SWITCH-SHIP")
            stopped = act(a, st, "pause", scope=SHIP)
            assert "STATION_BUSY" in stopped["blockers"] and stopped["counts"]["recording"] == 1, stopped
            assert act(a, stopped, "plan", 409, target=NEXT, fault="none")["code"] == "STATION_BUSY"
            assert post(s, "/edge/v1/scans", {}, 409)["code"] == "SWITCH_PAUSED"
            tare = dict(packaging_g=180, ice_g=300, other_tare_g=0)
            post(s, f"/lab/device?station={SHIP}&sid={sid}&action=standard", tare)
            command(s, sid, tid, "SET_TARE", **tare, tare_record_id=key())
            time.sleep(0.3)
            command(s, sid, tid, "SEAL", weight_version=2, seal_ref="SEAL-01")
            url = "/lab/archive?station=" + SHIP
            original = get(s, url)
            old = original["rows"][0]
            assert not old["verified"] and "summary" not in original
            board = get(a, STATE)
            assert not board["blockers"] and board["counts"]["pending"] == 1, board
            staged = act(a, board, "plan", target=NEXT, fault="none")
            ident = staged["pending"]["id"]
            assert staged["active"] == defaults() and staged["pending"]["backup_id"]
            assert act(a, staged, "apply", 403, id=ident)["code"] == "SAME_OPERATOR"
            assert post(h, "/v1/returns", {}, 409)["code"] == "SWITCH_PAUSED"
            assert action(a, "request", staged["pending"]["backup_id"], 409)["code"] == "SWITCH_BUSY"
            switched = act(b, staged, "apply", id=ident)
            assert switched["active"] == NEXT and switched["previous"] == defaults(), switched
            assert switched["paused"] == [SHIP] and not switched["pending"]
            assert act(b, staged, "apply", 409, id=ident)["code"] == "SWITCH_STALE"
            doc = report(a, switched, "upgrade")
            assert doc["status"] == "APPLIED" and doc["counts"]["pending"] == 1
            projected = get(s, url)
            assert projected["summary"]["pending"] == 1
            assert projected["rows"][0]["digest"] == old["digest"]
            post(s, "/lab/archive/" + old["id"] + "?station=" + SHIP, {})
            signed = get(s, url)
            assert signed["summary"]["verified"] == 1
            receipt = signed["rows"][0]["receipt"]
            assert receipt and signed["rows"][0]["inspection"]["status"] == "VERIFIED"
            with create(a, "shiftlead07", "SUPERVISOR"), create(a, "receiving07", "RECEIVER") as receiver:
                received = receiving(receiver)
                assert get(receiver, "/lab/archive?station=" + RC)["summary"]["verified"] == 1
            staged = act(a, switched, "rollback")
            reverted = act(b, staged, "apply", id=staged["pending"]["id"])
            doc = report(b, reverted, "rollback")
            assert (
                doc["kind"] == "rollback" and doc["status"] == "APPLIED" and doc["counts"]["receipts"] == 2
            )
            assert reverted["active"] == defaults() and reverted["previous"] == NEXT
            assert reverted["paused"] == [SHIP] and repo.data["active"] == generation
            restored = get(s, url)
            assert "summary" not in restored and restored["rows"][0]["receipt"] == receipt
            assert restored["rows"][0]["digest"] == old["digest"]
            assert received and len({x["id"] for x in restored["rows"]}) == 1
        with Repository(home).live() as env, users(env) as (a, b, h, s):
            st = get(a, STATE)
            assert st["active"] == defaults() and st["paused"] == [SHIP]
            assert st["counts"]["receipts"] == 2 and env.repo.data["active"] == generation
            assert get(s, url)["rows"][0]["receipt"] == receipt
            assert not act(b, st, "resume", scope=SHIP)["paused"]
            assert issue(s)["actor_id"] == "sender1"


def test_h07_fault_after_activation_preserves_last_known_good_selection(tmp_path):
    with locked(tmp_path):
        repo = Repository(tmp_path)
        with repo.live() as env, users(env) as (a, b, h, s):
            current = get(a, STATE)
            assert not current["blockers"], current
            order(h)
            tid = issue(s)["shift_ticket_id"]
            sid = recording(s, tid, "FAULT-SHIP")
            assert act(a, current, "plan", 409, target=NEXT, fault=SHIP)["code"] == "STATION_BUSY"
            tare = dict(packaging_g=180, ice_g=300, other_tare_g=0)
            post(s, f"/lab/device?station={SHIP}&sid={sid}&action=standard", tare)
            command(s, sid, tid, "SET_TARE", **tare, tare_record_id=key())
            time.sleep(0.3)
            command(s, sid, tid, "SEAL", weight_version=2, seal_ref="SEAL-01")
            url = "/lab/archive?station=" + SHIP
            pending = get(s, url)["rows"][0]
            assert not pending["verified"]
            target = defaults() | {SHIP: "v2"}
            staged = act(a, current, "plan", target=target, fault=SHIP)
            result = act(b, staged, "apply", id=staged["pending"]["id"])
            assert not result["isolated"] and result["active"] == defaults(), result
            last = report(a, result, "fault")
            save("fault-pin", dict(fingerprint=current["fingerprint"]))
            assert last["status"] == "ROLLED_BACK" and last["error"] == "PROBE_FAILED"
            assert last["differences"] == 0 and not result["previous"]
            assert not repo.data["switching"]["journal"] and last["counts"]["pending"] == 1
            preserved = get(s, url)["rows"]
            assert len(preserved) == 1 and preserved[0]["digest"] == pending["digest"]
            post(s, "/lab/archive/" + pending["id"] + "?station=" + SHIP, {})
            uploaded = get(s, url)["rows"][0]
            assert uploaded["verified"] and uploaded["receipt"] and uploaded["digest"] == pending["digest"]
            assert get(a, STATE)["counts"]["receipts"] == 1

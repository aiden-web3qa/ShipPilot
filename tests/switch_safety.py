"""A later component failure and a durable, interrupted activation, using only scratch files."""

import shutil
import sqlite3
from contextlib import closing
from datetime import timedelta

from core.common import now, utc
from pilot import switch_runtime as runtime
from pilot import switchboard as sw
from pilot.persist_service import Repository, locked
from tests.continuity_flow import create
from tests.identity_floor import get, post
from tests.storage_service import action, order, users
from tests.switch_flow import NEXT, STATE, act, report, save


def test_h07_watchdog_reopens_verified_pair_with_new_orders_only(tmp_path, monkeypatch):
    directory = tmp_path / "signed-components"
    shutil.copytree(runtime.ROOT, directory)
    monkeypatch.setattr(runtime, "ROOT", directory)
    home = tmp_path / "h7"
    with locked(home):
        with Repository(home).live() as env, users(env) as (a, b, h, s):
            st = get(a, STATE)
            pin = st["fingerprint"]
            pending = act(a, st, "plan", target=NEXT, fault="none")
            active = act(b, pending, "apply", id=pending["pending"]["id"])
            assert active["active"] == NEXT
            order(h)
            assert get(a, STATE)["counts"]["orders"] == 1
            generation = env.repo.data["active"]
        with Repository(home).live() as env, users(env) as (a, b, h, s):
            assert get(a, STATE)["active"] == NEXT
            artifact = directory / "edge-v2.json"
            artifact.write_bytes(artifact.read_bytes() + b" ")
            recovered = get(b, STATE)
            assert not recovered["isolated"] and recovered["active"] == runtime.defaults(), recovered
            assert recovered["previous"] is None and recovered["fingerprint"] == pin
            assert recovered["counts"]["orders"] == recovered["counts"]["cases"] == 1
            assert env.repo.data["active"] == generation
            doc = report(b, recovered, "watchdog")
            save("watchdog-pin", dict(fingerprint=pin))
            assert doc["trigger"] == "watchdog" and doc["origin_id"] == active["last"]["id"]
            assert doc["status"] == "ROLLED_BACK" and doc["error"] == "SWITCH_PACKAGE"
            assert act(a, recovered, "plan", 409, target=NEXT, fault="none")["code"] == "SWITCH_PACKAGE"
            assert "summary" not in get(s, "/lab/archive?station=ST-03")


def test_h07_restart_after_activation_before_commit_restores_previous(tmp_path, monkeypatch):
    with locked(tmp_path):
        with Repository(tmp_path).live() as env, users(env) as (a, b, h, s):
            order(h)
            p = act(a, get(a, STATE), "plan", target=NEXT, fault="none")
            original = env.repo.data["active"]

            def interrupted(*args):
                raise OSError("simulated stop before commit")

            with monkeypatch.context() as scoped:
                scoped.setattr(sw, "_finish", interrupted)
                assert act(b, p, "apply", 409, id=p["pending"]["id"])["code"] == "SWITCH_BLOCKED"
            control = Repository(tmp_path).data["switching"]
            assert control["active"] == NEXT and control["journal"] and not control["pending"]
            assert post(h, "/v1/returns", {}, 409)["code"] == "SWITCH_ISOLATED"
        with Repository(tmp_path).live() as env, users(env) as (a, b, h, s):
            st = get(a, STATE)
            assert st["active"] == runtime.defaults() and not st["isolated"], st
            assert env.repo.data["active"] == original and st["counts"]["cases"] == 1
            doc = report(a, st, "interrupted")
            save("interrupted-pin", dict(fingerprint=st["fingerprint"]))
            assert doc["error"] == "SWITCH_INTERRUPTED" and doc["status"] == "ROLLED_BACK"
            assert not env.repo.data["switching"]["journal"]


def test_h07_shutdown_does_not_approve_pending_request(tmp_path):
    with locked(tmp_path):
        with Repository(tmp_path).live() as env, users(env) as (a, b, h, s):
            pending = act(a, get(a, STATE), "plan", target=NEXT, fault="none")
        with Repository(tmp_path).live() as env, users(env) as (a, b, h, s):
            restored = get(b, STATE)
            assert not restored["pending"] and restored["active"] == runtime.defaults()
            assert act(b, pending, "apply", 409, id=pending["pending"]["id"])["code"] == "SWITCH_STALE"
            assert restored["events"][0]["reason"] == "RESTART"


def test_h07_assistance_off_manual_review_still_reaches_case_validation(tmp_path):
    with locked(tmp_path), Repository(tmp_path).live() as env, users(env) as (a, b, h, s):
        order(h)
        with create(a, "lead07", "SUPERVISOR") as lead, create(a, "risk07", "RISK") as risk:
            path = "/v2/returns/R-01/assist"
            task = post(
                risk, path + "/photos", dict(case_version=1, previous=0, kind="OCR", demo="match"), 202
            )
            paused = act(a, get(a, STATE), "pause", scope="assist")
            assert get(lead, path)["paused"]
            assert post(lead, path + "/graph", {}, 409)["code"] == "SWITCH_PAUSED"
            graph = risk.get(path + "/graph")
            assert graph.status_code == 409 and graph.json()["code"] == "SWITCH_PAUSED"
            assert post(risk, path + "/photos", {}, 409)["code"] == "SWITCH_PAUSED"
            pending = get(risk, path)["OCR"]
            result = post(
                risk,
                path + "/confirm",
                dict(
                    task_id=task["task_id"],
                    revision=pending["revision"],
                    tracking="001",
                    seal="F-29",
                    reason="辅助分析暂停后人工确认",
                ),
            )
            assert result["manual"]["tracking"] == "001"
            act(b, paused, "resume", scope="assist")
            assert not get(lead, path)["paused"]


def test_h07_outstanding_permit_expires_before_approval(tmp_path):
    with locked(tmp_path), Repository(tmp_path).live() as env, users(env) as (a, b, h, s):
        with closing(sqlite3.connect(env.root / "appeal.sqlite3")) as db:
            with db:
                db.execute(
                    "insert into permit values(?,?,?,?,?,?)",
                    (
                        "hidden-read-token",
                        "dossier",
                        "ref",
                        "agent",
                        "report",
                        utc(now() + timedelta(seconds=90)),
                    ),
                )
            blocked = get(a, STATE)
            assert "READER_ACTIVE" in blocked["blockers"] and blocked["counts"]["permits"] == 1
            assert "hidden-read-token" not in str(blocked)
            assert act(a, blocked, "plan", 409, target=NEXT, fault="none")["code"] == "SWITCH_BLOCKED"
            with db:
                db.execute("update permit set expires=?", (utc(now() - timedelta(seconds=5)),))
            assert "READER_ACTIVE" not in get(b, STATE)["blockers"]


def test_h07_mismatched_safety_point_never_activates(tmp_path):
    with locked(tmp_path), Repository(tmp_path).live() as env, users(env) as (a, b, h, s):
        plan = act(a, get(a, STATE), "plan", target=NEXT, fault="none")
        ident = plan["pending"]["backup_id"]
        seal = env.repo.witness / (ident + ".seal")
        data = seal.read_bytes()
        try:
            seal.write_bytes(data[:-1])
            assert act(b, plan, "apply", 409, id=plan["pending"]["id"])["code"] == "BASELINE_INVALID"
            assert get(a, STATE)["active"] == runtime.defaults()
        finally:
            seal.write_bytes(data)
        act(b, plan, "cancel", id=plan["pending"]["id"])
        assert action(a, "verify", ident)["healthy"]

"""Restart, integrity, timed backups and two-person recovery in isolated Windows directories."""

import time
from contextlib import ExitStack, contextmanager

import pytest

from core.common import Problem
from lab.replay import read
from lab.server import serve
from pilot.persist_check import crosscheck
from pilot.persist_service import Repository, locked
from tests.identity_floor import INITIAL, NEW, SHIP, command, get, issue, post, recording
from tests.identity_gateway import identify, login, new_client
from tests.test_service import key

ACTIONS = "/storage/actions"
STATE = "/storage/state"
REASON = "验证订单及录像签收凭证"


@contextmanager
def users(env):
    with serve(env.app) as url, ExitStack() as stack:

        def browser():
            return stack.enter_context(new_client(url))

        a = browser()
        setup = env.accounts.requires_setup()
        if setup:
            identify(
                a,
                "setup",
                dict(
                    username="rootadmin", password=INITIAL, display="主管理员", code=env.accounts.bootstrap
                ),
            )
            a.headers["X-User"] = "rootadmin"
        else:
            login(a, "rootadmin", INITIAL)
        crew = [a]
        for user, role in [("secondadmin", "ADMIN"), ("service1", "SERVICE"), ("sender1", "PACKER")]:
            if setup:
                identify(
                    a,
                    "create",
                    dict(
                        username=user,
                        display=user,
                        password=INITIAL,
                        roles=[role],
                        reason=REASON,
                        expires_at=None,
                    ),
                )
            h = browser()
            login(h, user, INITIAL if setup else NEW)
            if setup:
                identify(h, "password", dict(current=INITIAL, password=NEW))
            crew.append(h)
        crew[-1].headers["X-Station"] = SHIP
        yield tuple(crew)


def order(h):
    for i in (0, 7):
        exchange = read("02")["exchanges"][i]
        post(h, exchange["path"], exchange["body"])


def action(h, name, ident="", code=200):
    return post(h, ACTIONS, dict(action=name, id=ident, reason=REASON), code)


def capture(h, admin):
    tid = issue(h)["shift_ticket_id"]
    sid = recording(h, tid, "CA-" + SHIP)
    assert action(admin, "backup", code=409)["code"] == "STATION_BUSY"
    tare = dict(packaging_g=180, ice_g=300, other_tare_g=0)
    post(h, f"/lab/device?station={SHIP}&sid={sid}&action=standard", tare)
    command(h, sid, tid, "SET_TARE", **tare, tare_record_id=key())
    time.sleep(0.25)
    command(h, sid, tid, "SEAL", weight_version=2, seal_ref="SEAL-01")
    item = get(h, "/lab/archive?station=" + SHIP)["rows"][0]
    post(h, "/lab/archive/" + item["id"] + "?station=" + SHIP, {})
    record = get(h, "/lab/archive?station=" + SHIP)["rows"][0]
    assert record["verified"]
    return record


def test_storage_signed_order_survives_restart_drill_and_switch(tmp_path):
    home = tmp_path / "仓库 A"
    with locked(home):
        repo = Repository(home)
        with repo.live() as env, users(env) as (a, b, h, sender):
            old = repo.data["active"]
            assert get(a, STATE)["healthy"]
            order(h)
            original = capture(sender, a)
            state = crosscheck(env)
            assert state["orders"] == state["cases"] == state["receipts"] == 1
            assert state["edge"]["verified"] == 1
            assert h.get(STATE).status_code == 403
            assert action(h, "backup", code=403)["code"] == "ACCOUNT_DENIED"
            boot = env.boot
            token = next(iter(a.cookies.values()))
            public = env.anchor_sign.public_key().public_bytes_raw()
        repo = Repository(home)
        with repo.live() as env, users(env) as (a, b, h, sender):
            assert env.boot != boot and env.anchor_sign.public_key().public_bytes_raw() == public
            with pytest.raises(Problem):
                env.accounts.principal(token)
            assert get(sender, "/lab/archive?station=" + SHIP)["rows"][0]["receipt"] == original["receipt"]
            assert repo.data["active"] == old
            before = action(a, "backup")["backups"][0]
            identify(
                a,
                "create",
                dict(
                    username="shiftlead",
                    display="仓库主管",
                    roles=["SUPERVISOR"],
                    password=INITIAL,
                    reason=REASON,
                    expires_at=None,
                ),
            )
            with new_client(str(a.base_url).rstrip("/")) as lead:
                login(lead, "shiftlead", INITIAL)
                identify(lead, "password", dict(current=INITIAL, password=NEW))
                url = "/v1/evidence/" + original["id"]
                version = get(lead, url)["version"]
                held = post(
                    lead,
                    url + "/holds",
                    dict(
                        expected_version=version,
                        action="HOLD",
                        hold_id=None,
                        reason=REASON,
                        review_at="2099-01-01T00:00:00.000Z",
                    ),
                )
                assert held["frozen"]
            assert action(a, "request", before["id"], 409)["code"] == "NEWER_STATE"
            item = action(a, "backup")["backups"][0]
            ident = item["id"]
            assert action(a, "request", ident, 409)["code"] == "DRILL_REQUIRED"
            assert action(a, "drill", ident)["backups"][0]["drill"]["receipts"] == 1
            assert action(a, "request", ident)["pending"]["actor"] == "rootadmin"
            assert action(a, "approve", ident, 403)["code"] == "SAME_OPERATOR"
            assert action(b, "approve", ident)["pending"]["approved"]
            assert repo.data["backups"][0]["kind"] == "safety"
            assert post(sender, "/v1/shifts", env.shift_body(SHIP), 409)["code"] == "PENDING_CHANGE"
            identify(a, "password", dict(current=INITIAL, password=NEW))
        repo = Repository(home)
        with repo.live() as env:
            assert repo.data["active"] == old and not repo.pending()
            assert any(e["action"] == "invalidated" for e in repo.data["events"])
            assert crosscheck(env)["receipts"] == 1
            with serve(env.app) as url, new_client(url) as a, new_client(url) as b:
                login(a, "rootadmin", NEW)
                login(b, "secondadmin", NEW)
                action(a, "request", ident)
                action(b, "approve", ident)
        repo = Repository(home)
        with repo.live() as env:
            assert crosscheck(env)["holds"] == 1
            assert repo.data["previous"] == old != repo.data["active"]
            assert (repo.generations / old / "business/station.sqlite3").exists()
            assert not repo.eligible(repo.get(ident))
            state = crosscheck(env)
            assert (
                state["orders"] == state["evidence"] == state["receipts"] == state["edge"]["verified"] == 1
            )
            with serve(env.app) as url, new_client(url) as a, new_client(url) as h:
                login(a, "rootadmin", NEW)
                login(h, "sender1", NEW)
                h.headers["X-Station"] = SHIP
                assert get(h, "/lab/archive?station=" + SHIP)["rows"][0]["receipt"] == original["receipt"]
                assert issue(h)["actor_id"] == "sender1"
                assert action(a, "request", ident, 409)["code"] == "NEWER_STATE"


def test_storage_offline_switch_when_active_cluster_unavailable(tmp_path):
    import json
    import os
    from datetime import datetime
    from pathlib import Path

    from core.common import now
    from pilot.accounts import Accounts
    from pilot.recover import inspect_bundle, offline

    home = tmp_path / "main"
    vault = tmp_path / "external"
    with locked(home):
        # Adopt account-only installations without modifying existing credentials.
        assert Accounts(home / "accounts.sqlite3").requires_setup()
        repo = Repository(home, vault)
        with repo.live() as env, users(env) as (a, b, h, sender):
            order(h)
            old = repo.data["active"]
            assert get(a, STATE)["external"]
        repo = Repository(home)
        assert repo.external and repo.base.parent == vault
        point = repo.data["backups"][0]
        assert point["kind"] == "shutdown"
        ident = point["id"]
        marker = repo.generations / old / "pg/cluster.json"
        failed_at = now()
        timer = time.monotonic()
        marker.rename(marker.with_suffix(".damaged"))
        with pytest.raises(Problem, match="MISSING_PG"):
            with repo.live():
                pytest.fail("must not manufacture a new cluster")
        assert Repository(home).data["active"] == old
        with pytest.raises(Problem, match="ACCOUNT_DENIED"):
            offline(repo, "list", "service1", NEW)
        assert offline(repo, "verify", "rootadmin", INITIAL, ident)["id"] == ident
        assert offline(repo, "drill", "rootadmin", INITIAL, ident)["drill"]["cases"] == 1
        offline(repo, "request", "rootadmin", INITIAL, ident, REASON)
        with pytest.raises(Problem, match="SAME_OPERATOR"):
            offline(repo, "approve", "rootadmin", INITIAL, ident, REASON)
        offline(repo, "approve", "secondadmin", NEW, ident, REASON)
        repo = Repository(home)
        with repo.live() as env:
            assert crosscheck(env)["cases"] == 1 and repo.data["active"] != old
            assert marker.with_suffix(".damaged").is_file()
            with users(env) as (a, b, h, sender):
                recovered = capture(sender, a)
                assert recovered["verified"]
                checks = crosscheck(env)
                assert checks["receipts"] == checks["edge"]["verified"] == 1
                seconds = round(time.monotonic() - timer, 3)
                if location := os.getenv("STORAGE_REPORT"):
                    dest = Path(location)
                    dest.mkdir(parents=True, exist_ok=True)
                    report = dict(
                        simulated=True,
                        fixture="inactive-cluster-marker",
                        prior_orders=1,
                        prior_cases=1,
                        prior_receipts=point["checks"]["receipts"],
                        unrecovered_receipts=[],
                        new_verified=checks["receipts"],
                        failure_at=failed_at.isoformat(),
                        snapshot_at=point["at"],
                        rpo_seconds=round(
                            (failed_at - datetime.fromisoformat(point["at"])).total_seconds(), 3
                        ),
                        rto_seconds=seconds,
                        automated_approval=True,
                    )
                    (dest / "recovery.json").write_text(json.dumps(report, indent=2), "utf8")
        isolated = tmp_path / "仅供核验"
        result = inspect_bundle(repo.base / ident, home / "storage.key", isolated)
        assert result["isolated"] and result["checks"]["cases"] == 1
        assert (isolated / "verified.json").is_file()
        with pytest.raises(Problem, match="OUTPUT_EXISTS"):
            inspect_bundle(repo.base / ident, home / "storage.key", isolated)
        with pytest.raises(Problem, match="ISOLATED"):
            Repository(isolated)


def test_storage_scheduler_and_retention_resist_corruption(tmp_path, monkeypatch):
    from datetime import timedelta

    from core.common import now, utc
    from pilot import persist_pg

    with locked(tmp_path):
        repo = Repository(tmp_path, keep=2)
        with repo.live() as env:
            first = repo.data["backups"][0]
            assert not repo.due()
            repo.data["last_auto"] = utc(now() - timedelta(minutes=16))
            assert not repo.state()["healthy"]
            with monkeypatch.context() as m:

                def fail(*args):
                    raise OSError("interrupted")

                m.setattr(persist_pg, "dump", fail)
                assert not repo.due()
            assert repo.state()["last_error"] == "BACKUP_FAILED"
            assert repo.data["backups"] == [first]
            assert repo.due() and repo.state()["healthy"]
            assert repo.due(force=True)
            assert len(repo.data["backups"]) == 2 and not (repo.base / first["id"]).exists()
            for _ in range(3):
                repo.backup("manual")
            assert [r["kind"] for r in repo.data["backups"]] == ["manual", "manual", "auto", "auto"]
            damaged = repo.data["backups"][0]
            path = repo.base / damaged["id"] / "0"
            path.write_bytes(path.read_bytes()[:-1])
            with pytest.raises(Problem, match="BACKUP_INVALID"):
                repo.verify(damaged)
            with pytest.raises(Problem, match="BACKUP_INVALID"):
                repo.drill(damaged, "admin")
            repo.verify(repo.data["backups"][1])
            assert not damaged["drill"] and env.root.parent.name == repo.data["active"]
            assert not any(tmp_path.glob("scratch-*"))


def test_storage_restart_after_disruption_and_copy_before_upgrade(tmp_path):
    from pilot import persist_pg

    with locked(tmp_path):
        repo = Repository(tmp_path)
        with repo.live() as env, users(env) as (a, b, h, sender):
            order(h)
            old = repo.data["active"]
        repo.data.update(clean=False)
        repo.save()
        with repo.live() as env:
            assert crosscheck(env)["orders"] == 1
            assert any(e["action"] == "recovered" for e in repo.data["events"])
        repo.data.update(version=persist_pg.VERSION - 1)
        repo.save()
        with repo.live() as env:
            assert repo.data["active"] != old
            assert repo.data["previous"] == old and repo.data["version"] == persist_pg.VERSION
            assert crosscheck(env)["orders"] == 1
            assert (repo.generations / old / "pg/data/PG_VERSION").is_file()
            assert any(e["action"] == "migrate" for e in repo.data["events"])

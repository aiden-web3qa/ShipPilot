"""End-to-end WH1 handover with real HTTP login, TLS and an isolated destination."""

import json
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.common import Problem
from pilot import dr_archive as dr
from pilot import dr_audit as audit
from pilot import dr_runtime as monitor
from pilot import net_hub as hub
from pilot import net_node as nodes
from pilot import net_wire as wire
from pilot.__main__ import workspace
from pilot.persist_archive import hashfile
from tests.continuity_flow import create
from tests.identity_floor import get, post
from tests.net_flow import ACTION, STATE, command
from tests.storage_service import users
from tools.dr_soak import action, cycle, enroll, listening, port, wait


def evidence(name, fields):
    if output := os.getenv("DR_REPORT"):
        dest = Path(output)
        (dest / name).write_text(
            json.dumps(dict(simulated=True, production_open=False, field_signed=False, **fields), indent=2)
            + "\n",
            "utf8",
        )


def activate(home, ident):
    return dr.activate(
        home,
        ident,
        "dr-chief",
        "Isolated primary, checked receipts and station queues",
        source_offline=True,
        reconciled=True,
    )


def test_verified_move_resumes_supervisor_work(tmp_path, monkeypatch):
    primary, secondary = tmp_path / "primary", tmp_path / "replacement"
    custody = tmp_path / "independent"
    custody.mkdir()
    vault, key = tmp_path / "vault", tmp_path / "escrow"
    original = hub.initialize(primary, port=port())
    dr.configure(primary, vault, key, ledger=custody / "ledger")
    with listening(primary):
        edge = enroll(tmp_path, primary, "ST-03")
        with nodes.station(edge) as client:
            client.sync()
            old = cycle(primary, client, "DR-OLD-001", True)
            point = dr.backup(primary)
            assert point["receipts"] == 1 and not point["pending"]
            ref = custody / "ledger" / (point["archive"] + ".json")
            current = audit.inventory(primary, custody / "last.json")
            assert current["receipts"] == 1
            assert json.loads(ref.read_bytes())["proofs"].keys() == {old}
            fault = hub.seconds()
            start = time.monotonic()
    primary.rename(tmp_path / "offline")
    copy = custody / point["archive"]
    shutil.copytree(vault / point["archive"], copy)
    escrow = tmp_path / "other-key"
    shutil.copyfile(key, escrow)
    verified = dr.verify(copy, escrow)
    assert hashfile(ref) == verified["ledger_sha256"]
    report = dr.restore(copy, escrow, secondary, port=port())
    assert report["isolated"] and report["fingerprint"] != original["fingerprint"]
    with pytest.raises(Problem, match="DR_ISOLATED"):
        monitor.preflight(secondary)
    with pytest.raises(Problem, match="DR_COMPARE_REQUIRED"):
        activate(secondary, copy.name)
    compare = audit.compare(secondary, custody / "last.json", current["sha256"])
    assert compare["matched"] and compare["ledger"] and compare["same_source"]
    assert activate(secondary, copy.name)["activated"]
    with pytest.raises(Problem, match="DR_NOT_CONFIGURED"):
        monitor.preflight(secondary)
    dr.configure(secondary, tmp_path / "another-vault", tmp_path / "another-key")
    for name in list(os.environ):
        if name.startswith(("CELERY_", "P2_REDIS_", "SHIP_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("SHIP_HUB_HOME", str(secondary))
    cfg = SimpleNamespace(storage_test=False, smoke=False, engineering=False)
    with (
        listening(secondary),
        workspace(cfg) as (env, _),
        users(env) as (admin, _, _, sender),
        create(admin, "drchief", "SUPERVISOR") as boss,
    ):
        assert sender.get(STATE).status_code == 403

        def read():
            return get(boss, STATE)

        def submit(op, **fields):
            return post(boss, ACTION, command(read(), op, **fields))

        assert read()["runtime"]["ready"]
        assert all(k not in json.dumps(read()["runtime"]) for k in ("owner", "vault", "key", str(tmp_path)))
        with hub.transaction(secondary) as c:
            assert hub.verify(c, old)["parcel"] == "DR-OLD-001"
        old_config = wire.load(edge / "access.json")
        with pytest.raises(Problem, match="NET_AUTH"):
            wire._call(
                hub.profile(secondary),
                "/v1/sync",
                old_config["token"],
                dict(station="ST-03", device=old_config["device"], data={}),
            )
        root = tmp_path / "replacement-node"
        root.mkdir()
        with nodes.station(enroll(root, secondary, "ST-03")) as current_node, current_node.running():
            current_node.sync()
            for alert in read()["alerts"]:
                if not alert["closed"]:
                    submit("claim", alert=alert["id"])
                    submit("close", alert=alert["id"], reason="Reconciled source and replacement")
            submit("assign", station="ST-03", parcel="DR-NEW-002")
            assert current_node.sync()["job"]["parcel"] == "DR-NEW-002"
            current_node.act("start")
            current_node.sync()
            current_node.act("finish")
            fresh = current_node.sync()["last_receipt"]
            assert {j["receipt"] for j in read()["jobs"]} == {old, fresh}
            with hub.transaction(secondary) as c:
                for receipt in (old, fresh):
                    assert set(hub.verify(c, receipt)["media"]) == {"top", "side"}
            restored = hub.seconds()
            elapsed = round(time.monotonic() - start, 3)
            assert 0 <= report["source_at"] <= fault <= restored
            final = dr.backup(secondary)
            assert final["receipts"] == 2
            evidence(
                "recovery.json",
                dict(
                    snapshot=report["source_at"],
                    interruption=fault,
                    resumed=restored,
                    window_s=fault - report["source_at"],
                    elapsed_s=elapsed,
                    receipts=[old, fresh],
                    reconciled=True,
                    primary_offline=True,
                    old_token_refused=True,
                    new_supervisor_session=True,
                    field_target_approved=False,
                ),
            )


def test_degraded_service_allows_completion_but_blocks_new_work(tmp_path):
    home = tmp_path / "hub"
    key = tmp_path / "key"
    hub.initialize(home, port=port())
    dr.configure(home, tmp_path / "vault", key, interval=3600)
    with listening(home), nodes.station(enroll(tmp_path, home, "RC-02")) as client, client.running():
        client.sync()
        action(home, "assign", station="RC-02", parcel="DR-KEEP-01")
        assert client.sync()["job"]
        client.act("start")
        client.sync()
        away = key.rename(tmp_path / "away")
        wait(lambda: hub.board(home)["runtime"]["state"] == "DEGRADED", 15)
        client.act("finish")
        assert client.sync()["last_receipt"]
        with pytest.raises(Problem, match="DR_NOT_READY"):
            action(home, "assign", station="RC-02", parcel="DR-KEEP-02")
        assert len(hub.board(home)["jobs"]) == 1
        away.rename(key)
        wait(lambda: hub.board(home)["runtime"]["ready"], 15)
        cycle(home, client, "DR-KEEP-02", True)
    assert monitor.health(home)["state"] == "STOPPED"
    assert not monitor.health(home)["ready"]


def test_seven_days_accelerated(tmp_path, monkeypatch):
    home = tmp_path / "hub"
    vault = tmp_path / "vault"
    key = tmp_path / "key"
    hub.initialize(home, port=port())
    dr.configure(home, vault, key, interval=900, keep=3)
    base = hub.seconds()
    clock = [base]
    monkeypatch.setattr(hub, "seconds", lambda: clock[0])
    daily = []
    count = 0
    point = {"next_due": base}
    for _day in range(7):
        for hour in range(24):
            for quarter in range(4):
                # The scheduler measures its next interval from the successful retry.
                clock[0] = point["next_due"]
                if hour == 10 and quarter == 1:
                    hold = key.rename(tmp_path / "removed")
                    assert dr.tick(home)["error"] == "DR_KEY"
                    assert not dr.tick(home)["created"]
                    hold.rename(key)
                    clock[0] += 5
                point = dr.tick(home)
                count += 1
                assert point["created"] and point["sequence"] == count and not point["error"]
                assert not dr.tick(home)["created"]
        assert len([item for item in vault.iterdir() if item.is_dir()]) == 3
        assert dr.verify(vault / point["archive"], key)["verified"]
        daily.append(point["sequence"])
    assert count == 672
    evidence(
        "calendar.json",
        dict(
            clock="injected",
            days=7,
            per_day=96,
            snapshots=count,
            simulated_span_seconds=clock[0] - base,
            cumulative=daily,
            failures_injected=7,
            recovered=7,
            retained=3,
        ),
    )

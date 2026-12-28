"""Service health, independent inventory and isolation boundary tests."""

import json
import sys
import threading

import pytest

from core.common import Problem
from pilot import dr_archive as archive
from pilot import dr_audit as audit
from pilot import dr_runtime as runtime
from pilot import net_hub as hub
from pilot import net_server as server
from pilot import net_wire as wire
from pilot.persist_archive import encode, hashfile
from tests.hub_process import local
from tools.dr_soak import port

AT = 1800000000
GOOD = dict(state="RUNNING", at=AT, last_success=AT - 10, next_due=AT + 30, failures=0, expires=AT + 50)


@pytest.fixture
def installed(tmp_path):
    home = tmp_path / "center"
    vault = tmp_path / "vault"
    key = tmp_path / "key"
    local(home)
    archive.configure(home, vault, key, ledger=tmp_path / "ledger")
    return home, vault, key


@pytest.mark.parametrize(
    "field,value,expected",
    [
        ("at", AT - 15, "RUNNING"),
        ("at", AT - 16, "STALE"),
        ("at", AT + 1, "STALE"),
        ("expires", AT, "DEGRADED"),
        ("expires", AT + 1, "RUNNING"),
        ("next_due", AT - 60, "RUNNING"),
        ("next_due", AT - 61, "DEGRADED"),
        ("last_success", 0, "DEGRADED"),
        ("last_success", AT + 1, "DEGRADED"),
        ("failures", 1, "DEGRADED"),
        ("failures", -1, "UNKNOWN"),
        ("next_due", False, "UNKNOWN"),
        ("expires", 2**53, "UNKNOWN"),
        ("state", "STOPPED", "STOPPED"),
        ("state", "FAILED", "FAILED"),
        ("state", "STARTING", "STARTING"),
        ("state", "n/a", "UNKNOWN"),
        ("at", "0", "UNKNOWN"),
        ("last_success", None, "UNKNOWN"),
    ],
)
def test_readiness_boundaries(field, value, expected):
    view = runtime._public(GOOD | {field: value, "secret": "private"}, AT)
    assert view["state"] == expected
    assert view["ready"] == (expected == "RUNNING") and "secret" not in view


@pytest.mark.parametrize(
    "case",
    [
        "key",
        "vault",
        "status",
        "index",
        "part",
        "owner",
        "ledger",
        "config",
        "config-missing",
        "ledger-dir",
    ],
)
def test_preflight_rejects_missing_or_corrupt_inputs(installed, case, tmp_path):
    home, vault, key = installed
    record = archive.backup(home)
    folder = vault / record["archive"]
    assert runtime.preflight(home)["simulated"]
    where = {
        "key": key,
        "vault": vault,
        "index": folder / "index",
        "owner": vault / archive.OWNER,
        "part": folder / "0",
        "config": home / archive.CONFIG,
        "status": home / archive.STATE,
        "config-missing": home / archive.CONFIG,
        "ledger": tmp_path / "ledger" / (record["archive"] + ".json"),
        "ledger-dir": tmp_path / "ledger",
    }[case]
    if case in ("config-missing", "vault", "ledger-dir"):
        where.rename(tmp_path / "away")
    else:
        where.write_bytes(b"{}")
    with pytest.raises(Problem):
        runtime.preflight(home)
    assert runtime.configured(home) and not runtime.health(home)["ready"]


@pytest.mark.parametrize(
    "name", ["backup-status.json", "runtime.json", "recovery.pending", "recovered.flag", "rotate.pending"]
)
def test_no_downgrade_when_marker_remains(tmp_path, name):
    home = tmp_path / "hub"
    local(home)
    assert not runtime.configured(home)
    (home / name).write_bytes(b"{}")
    assert runtime.configured(home) and runtime.health(home)["state"] == "UNKNOWN"
    with pytest.raises(Problem):
        runtime.preflight(home)


def test_failure_to_bind_invalidates_previous_state(installed, monkeypatch):
    home, _, _ = installed
    archive.backup(home)

    def bind_error(self):
        raise SystemExit(1)

    monkeypatch.setattr(server.uvicorn.Server, "run", bind_error)
    with pytest.raises(Problem, match="DR_RUNTIME"):
        runtime.run(home, threading.Event(), lambda: pytest.fail("unexpected ready signal"))
    assert runtime.health(home)["state"] == "FAILED"
    assert [r["state"] for r in wire.load(home / runtime.RECORD)["history"]] == ["STARTING", "FAILED"]


def test_runtime_cli_and_freshness(installed, monkeypatch, capsys):
    home, _, _ = installed
    point = archive.backup(home)
    monkeypatch.setattr(sys, "argv", ["hub-runtime", "--home", str(home), "--status"])
    assert runtime.main() == 3 and json.loads(capsys.readouterr().out)["state"] == "UNKNOWN"
    record = GOOD | dict(owner=point["owner"], pin=hub.profile(home)["fingerprint"], secret="fake-secret")
    (home / runtime.RECORD).write_bytes(encode(record))
    monkeypatch.setattr(hub, "seconds", lambda: AT)
    assert runtime.main() == 0
    output = capsys.readouterr().out
    assert "fake-secret" not in output and "pin" not in output and "owner" not in output
    assert not runtime.health(home, AT + 16)["ready"]
    (home / "rotate.pending").write_bytes(b"{}")
    assert runtime.main() == 3


@pytest.mark.parametrize(
    "fault",
    ["revision", "ledger", "pin", "missing", "pending", "checksum", "schema", "omitted", "corrupt-status"],
)
def test_activation_denied_on_unaccounted_work(installed, tmp_path, fault):
    home, vault, key = installed
    ident = archive.backup(home)["archive"]
    ref = tmp_path / "ledger" / (ident + ".json")
    target = tmp_path / "restore"
    archive.restore(vault / ident, key, target, port=port())
    if fault == "corrupt-status":
        (target / audit.REPORT).write_bytes(b"{}")
    elif fault != "omitted":
        doc = json.loads(ref.read_bytes())
        if fault in ("pin", "ledger"):
            doc[fault] = "a" * 64
        elif fault == "revision":
            doc["revision"] += 1
        elif fault == "missing":
            doc["proofs"]["2" * 32] = "3" * 64
        elif fault == "pending":
            doc["pending"]["8" * 32] = "9" * 64
        elif fault == "schema":
            doc["format"] = "WH1-receipts/2"
        other = tmp_path / "changed.json"
        other.write_bytes(encode(doc))
        if fault in ("checksum", "schema"):
            with pytest.raises(Problem):
                audit.compare(target, other, "0" * 64 if fault == "checksum" else hashfile(other))
        else:
            compare = audit.compare(target, other, hashfile(other))
            assert not compare["matched"]
            if fault == "missing":
                assert compare["receipts"]["missing"] == ["2" * 32]
    with pytest.raises(Problem):
        archive.activate(target, ident, "admin", "checked offline", source_offline=True, reconciled=True)
    with pytest.raises(Problem, match="DR_ISOLATED"):
        hub.board(target)
    assert audit.compare(target, ref, hashfile(ref))["matched"]


def test_cli_inventory_compares_held_snapshot(installed, tmp_path, monkeypatch, capsys):
    home, vault, key = installed
    ref = tmp_path / "control.json"
    monkeypatch.setattr(sys, "argv", ["audit", "inventory", "--home", str(home), "--out", str(ref)])
    assert audit.main() == 0
    pin = json.loads(capsys.readouterr().out)["sha256"]
    assert pin == hashfile(ref)
    with pytest.raises(Problem):
        audit.inventory(home, ref)
    with pytest.raises(Problem):
        audit.inventory(home, home / "file.json")
    ident = archive.backup(home)["archive"]
    target = tmp_path / "restored"
    archive.restore(vault / ident, key, target)
    monkeypatch.setattr(
        sys, "argv", ["audit", "compare", "--home", str(target), "--reference", str(ref), "--expect", pin]
    )
    assert audit.main() == 0
    assert json.loads(capsys.readouterr().out)["matched"]


def test_reconcile_individual_differences():
    a, b, c, d = [k * 32 for k in "abcd"]
    record = "0" * 64
    assert audit._diff({a: record, b: record, d: record}, {a: record, b: "1" * 64, c: record}) == dict(
        missing=[d], extra=[c], changed=[b]
    )


@pytest.mark.parametrize("name", ["hub", "vault", "key", "existing"])
def test_ledger_stays_independent(tmp_path, name):
    home = tmp_path / "hub"
    local(home)
    (tmp_path / "existing").mkdir()
    with pytest.raises(Problem):
        archive.configure(home, tmp_path / "vault", tmp_path / "key", ledger=tmp_path / name)
    assert not archive.status(home)["enabled"]

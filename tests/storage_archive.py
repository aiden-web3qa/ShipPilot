"""Authenticated export format, installation control and signer rotation without shared data."""

import os
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.exceptions import InvalidTag

from core.common import Problem, now, utc
from phase3.timeproof import validate_stored
from phase3.timeproof_legacy import project
from phase3.timeproof_tsa import DER, POLICY, query
from pilot import persist_archive as ar
from pilot.persist_service import Repository, locked


@pytest.fixture
def copy(tmp_path):
    key = os.urandom(32)
    raw = tmp_path / "manifest"
    raw.write_bytes(b"synthetic-order-private" + os.urandom(ar.BLOCK))
    empty = tmp_path / "empty"
    empty.touch()
    ident = uuid4().hex
    n = ar.pack(
        tmp_path, key, dict(id=ident), [("business/中文 目录/asset", raw), ("postgres/empty", empty)]
    )
    assert n > ar.BLOCK
    return tmp_path / ident, key, ident, raw


def test_storage_multiblock_and_empty_file_roundtrip(copy, tmp_path):
    folder, key, ident, raw = copy
    assert not any(b"synthetic-order-private" in item.read_bytes() for item in folder.iterdir())
    target = tmp_path / "restored"
    assert ar.unpack(folder, key, ident, target) == dict(id=ident)
    assert (target / "business/中文 目录/asset").read_bytes() == raw.read_bytes()
    assert not (target / "postgres/empty").read_bytes()
    with pytest.raises(FileExistsError):
        ar.unpack(folder, key, ident, target)


@pytest.mark.parametrize(
    "change",
    ["key", "index", "truncate", "substitute", "append", "extra", "missing", "wrong-point", "empty"],
)
def test_storage_rejects_broken_bundle(copy, change):
    folder, key, ident, raw = copy
    part = folder / "0"
    if change == "key":
        key = os.urandom(32)
    if change == "index":
        (folder / "index").write_bytes(b"damaged")
    if change == "truncate":
        part.write_bytes(part.read_bytes()[:-2])
    if change == "substitute":
        part.write_bytes(os.urandom(part.stat().st_size))
    if change == "append":
        part.write_bytes(part.read_bytes() + b"extra")
    if change == "extra":
        (folder / "unknown").write_bytes(b"extra")
    if change == "missing":
        part.unlink()
    if change == "wrong-point":
        ident = uuid4().hex
    if change == "empty":
        (folder / "1").write_bytes(b"extra")
    with pytest.raises((Problem, InvalidTag, ValueError)):
        ar.unpack(folder, key, ident)


@pytest.mark.parametrize(
    "name",
    [
        "../file",
        "D:/test",
        "/base",
        "dir/../file",
        r"a\x",
        "db:stream",
        "aux",
        "folder./data",
        ".",
        "x //a",
    ],
)
def test_storage_paths_checked_before_publish(tmp_path, name):
    source = tmp_path / "safe"
    source.write_bytes(b"data")
    ident = uuid4().hex
    with pytest.raises(Problem, match="BACKUP_INVALID"):
        ar.pack(tmp_path, os.urandom(32), dict(id=ident), [(name, source)])
    assert not (tmp_path / ident).exists()
    assert not list(tmp_path.glob(".partial-*"))


def test_storage_identity_lock_is_exclusive(tmp_path):
    with locked(tmp_path), pytest.raises(RuntimeError), locked(tmp_path):
        pytest.fail("second owner")
    with locked(tmp_path):
        assert True


@pytest.mark.parametrize(
    "issue",
    [
        "missing-key",
        "bad-key",
        "missing-control",
        "changed-control",
        "newer",
        "missing-account",
        "isolated",
    ],
)
def test_storage_block_initialization_when_metadata_lost(tmp_path, issue):
    repo = Repository(tmp_path)
    path = tmp_path / "storage.key"
    if issue == "missing-key":
        path.unlink()
    if issue == "bad-key":
        path.write_bytes(b"short")
    if issue == "missing-control":
        repo.control.unlink()
    if issue == "changed-control":
        repo.control.write_bytes(repo.control.read_bytes()[:-3])
    if issue == "newer":
        repo.data.update(version=888)
        repo.save()
    if issue == "missing-account":
        repo.data.update(active=uuid4().hex)
        repo.save()
    if issue == "isolated":
        (tmp_path / "ISOLATED").touch()
    with pytest.raises((Problem, InvalidTag)):
        Repository(tmp_path)._stage()
    assert not repo.accounts.exists()


@pytest.mark.parametrize(
    "options",
    [dict(keep=1), dict(keep=121), dict(interval=0), dict(interval=16), dict(backup_root="relative")],
)
def test_storage_refuses_unsafe_policy(tmp_path, options):
    with pytest.raises(Problem):
        Repository(tmp_path, **options)


def test_storage_denies_destination_inside_business(tmp_path):
    with pytest.raises(Problem, match="UNSAFE_DESTINATION"):
        Repository(tmp_path, tmp_path / "generations/nested")


def test_storage_pending_expires_or_invalidates_before_change(tmp_path):
    repo = Repository(tmp_path)
    repo.data.update(pending=dict(expires=utc(now() - timedelta(minutes=1)), id="a", approved=True))
    assert not repo.pending() and repo.data["events"][0]["action"] == "expired"
    repo.data.update(pending=dict(expires=utc(now() + timedelta(minutes=1)), id="b", approved=False))
    repo.change()
    saved = Repository(tmp_path)
    assert not saved.pending() and saved.data["events"][0]["action"] == "invalidated"
    assert saved.data["epoch"] == 1


def test_storage_old_simulated_timestamp_verifies_after_rotation(tmp_path):
    key = os.urandom(32)
    keys = ar.Keys(tmp_path, key, True)
    legacy = keys.legacy()
    view = project(*legacy)
    tsa = keys.timestamp()
    digest = view["manifest_sha256"]
    request = query(digest)
    response = tsa.issue(request)
    verified = tsa.verify(request, response, digest, datetime.fromisoformat(view["received_at"]))
    row = dict(
        digest=digest,
        policy=POLICY,
        receipt_id=view["receipt_id"],
        evidence_id=view["evidence_id"],
        manifest_version=1,
        state="VERIFIED_SIMULATION",
        query_der=request,
        response_der=response,
        verification=verified,
        issuer_der=tsa.signer.public_bytes(DER),
        root_der=tsa.root.public_bytes(DER),
        crl_der=tsa.crl.public_bytes(DER),
    )
    keys.renew()
    loaded = ar.Keys(tmp_path, key, False)
    current = loaded.timestamp()
    env = SimpleNamespace(persistent=True, durable_key=loaded, timeproof=SimpleNamespace(tsa=current))
    assert current.root.public_bytes(DER) != row["root_der"]
    assert project(*loaded.legacy()) == view
    assert validate_stored(env, row, view)["verified"]
    with pytest.raises(Problem, match="TRUST_ARCHIVE_CHANGED"):
        validate_stored(env, dict(row, root_der=b"wrong"), view)


def test_storage_crash_cleanup_is_confined_to_registered_work(tmp_path):
    repo = Repository(tmp_path)
    original = tmp_path / ("scratch-" + uuid4().hex)
    original.mkdir()
    (original / "user.data").write_bytes(b"preserve")
    with pytest.raises(RuntimeError, match="interrupted"), repo.scratch() as folder:
        (folder / "sensitive").write_bytes(b"discard")
        raise RuntimeError("interrupted")
    assert not folder.exists()
    ident = uuid4().hex
    lost = tmp_path / ("scratch-" + ident)
    lost.mkdir()
    (lost / "temporary").write_bytes(b"discard")
    repo.data.update(scratch=[ident])
    repo.save()
    restarted = Repository(tmp_path)
    with pytest.raises(Problem, match="SCRATCH_OWNER"):
        restarted._clear_scratch(original.name[8:])
    restarted._clear_scratch(ident)
    assert not lost.exists() and (original / "user.data").read_bytes() == b"preserve"


def test_storage_real_scheduler_retries_without_busy_loop(tmp_path, monkeypatch):
    from threading import Lock

    from pilot import persist_service as service

    repo = Repository(tmp_path)
    repo.env = SimpleNamespace(freeze=Lock())
    times = iter([False, False, False, True])
    calls = []

    def wait(t):
        assert t == 30
        return next(times)

    def backup(kind):
        assert repo.env.freeze.locked() and kind == "auto"
        calls.append(kind)
        if len(calls) == 1:
            raise Problem(409, "STATION_BUSY")
        repo.data.update(last_error="", last_auto=service.stamp())

    monkeypatch.setattr(repo.stopped, "wait", wait)
    monkeypatch.setattr(repo, "backup", backup)
    repo._schedule()
    assert calls == ["auto", "auto"] and repo.data["last_auto"]
    assert repo.data["events"][0]["reason"] == "STATION_BUSY"


def test_storage_failed_control_update_keeps_previous_commit(tmp_path, monkeypatch):
    repo = Repository(tmp_path)
    saved = repo.control.read_bytes()

    def reject(*args):
        raise OSError("full")

    monkeypatch.setattr(os, "replace", reject)
    with pytest.raises(OSError, match="full"):
        repo.change()
    assert repo.control.read_bytes() == saved and not list(tmp_path.glob("*.part"))
    assert Repository(tmp_path).data["epoch"] == 0


def test_storage_missing_disk_is_not_a_healthy_backup(tmp_path):
    repo = Repository(tmp_path / "main", tmp_path / "separate")
    repo.data["last_auto"] = utc(now())
    assert not repo.state()["healthy"]
    with pytest.raises(Problem, match="DESTINATION_CHANGED"):
        Repository(tmp_path / "main", tmp_path / "different")

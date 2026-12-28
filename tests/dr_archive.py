"""Real SQLite/TLS operations in disposable WH1 directories. No service installation."""

import json
import os
import shutil
import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest

from core.common import Problem
from pilot import dr_archive as dr
from pilot import dr_archive_db as checks
from pilot import dr_audit as audit
from pilot import net_hub as hub
from pilot import net_node as node
from pilot import net_wire as wire
from pilot import persist_archive as ar
from pilot.net_server import check
from tests.hub_process import local, process
from tests.net_wire import beat, invite, register
from tools.dr_soak import listening, wait

REASON = "Reconciled warehouse shift records"
ACK = dict(source_offline=True, reconciled=True)


@pytest.fixture
def source(tmp_path):
    hub_home = tmp_path / "hub"
    local(hub_home)
    return hub_home, tmp_path / "vault", tmp_path / "escrow.key"


@pytest.fixture
def ready(source):
    dr.configure(source[0], source[1], source[2], interval=60, keep=2)
    return source


@pytest.fixture
def saved(ready):
    home, vault, key = ready
    return home, vault / dr.backup(home)["archive"], key


def compare(home, vault, ident):
    reference = vault.with_name(vault.name + "-ledger") / (ident + ".json")
    assert audit.compare(home, reference, ar.hashfile(reference))["matched"]


@pytest.fixture
def staged(saved, tmp_path):
    _, archive, key = saved
    home = tmp_path / "staged"
    report = dr.restore(archive, key, home)
    compare(home, archive.parent, archive.name)
    return home, report["archive_id"]


def activate(home, ident):
    return dr.activate(home, ident, "operator", REASON, **ACK)


def test_legacy_off_until_configured_and_first_run(source):
    home, vault, key = source
    assert not dr.status(home)["enabled"]
    assert dr.tick(home) == dr.status(home)
    assert not vault.exists() and not key.exists()
    vault.mkdir()
    state = dr.configure(*source)
    assert state["enabled"] and state["interval"] == 900 and state["keep"] == 14
    assert not state["archive"] and not state["next_due"]
    assert key.stat().st_size == 32 and not key.is_relative_to(vault)
    with pytest.raises(Problem, match="DR_CONFIG"):
        dr.configure(*source)
    first = dr.tick(home)
    assert first["created"] and first["last_success"] and not first["error"]
    assert first["sequence"] == 1 and dr.verify(vault / first["archive"], key)["verified"]
    assert dr.status(home) == dict(first, created=False)
    assert dr.tick(home) == dr.status(home)


@pytest.mark.parametrize(
    ("interval", "keep"), [(9, 2), (86401, 2), (True, 2), (10.0, 2), (10, 1), (10, 121), (10, False)]
)
def test_invalid_policy_rejected_without_writes(source, interval, keep):
    home, vault, key = source
    with pytest.raises(Problem):
        dr.configure(source[0], source[1], source[2], interval=interval, keep=keep)
    assert not vault.exists() and not key.exists() and not dr.status(home)["enabled"]


@pytest.mark.parametrize(
    "case",
    ["relative", "inside", "key-in-vault", "key-in-home", "dot-dot", "existing", "nonempty", "missing"],
)
def test_never_reuse_or_nest_paths(source, case):
    home, vault, key = source
    marker = b"not ours"
    if case == "relative":
        vault = Path("vault")
    if case == "inside":
        vault = home / "nested"
    if case == "key-in-vault":
        vault.mkdir()
        key = vault / "key"
    if case == "key-in-home":
        key = home / "key"
    if case == "dot-dot":
        vault = home / ".." / "vault"
    if case == "existing":
        key.write_bytes(marker)
    if case == "nonempty":
        vault.mkdir()
        (vault / "unrelated").write_bytes(marker)
    if case == "missing":
        vault = vault / "missing"
    with pytest.raises(Problem):
        dr.configure(home, vault, key)
    if case == "nonempty":
        assert (vault / "unrelated").read_bytes() == marker
    if case == "existing":
        assert key.read_bytes() == marker
    assert not dr.status(home)["enabled"]


def test_clock_interval_backoff_and_immediate_manual(ready, monkeypatch):
    home, vault, key = ready
    at = [hub.seconds()]
    monkeypatch.setattr(hub, "seconds", lambda: at[0])
    first = dr.tick(home)
    at[0] += 59
    assert not dr.tick(home)["created"]
    at[0] += 1
    key_bytes = key.read_bytes()
    key.write_bytes(os.urandom(32))
    fault = dr.tick(home)
    assert fault["failures"] == 1 and fault["error"] == "DR_KEY" and fault["next_due"] == at[0] + 5
    assert fault["archive"] == first["archive"] and fault["last_success"] == first["last_success"]
    assert dr.tick(home) == fault
    at[0] += 5
    assert dr.tick(home)["next_due"] == at[0] + 10
    key.write_bytes(key_bytes)
    resumed = dr.backup(home)
    assert resumed["created"] and resumed["sequence"] == 2 and resumed["failures"] == 0
    assert dr.verify(vault / first["archive"], key)["verified"]
    at[0] -= 61
    assert dr.tick(home)["created"]


def test_tune_and_retention_even_with_same_timestamp(ready, monkeypatch):
    home, vault, key = ready
    at = hub.seconds()
    monkeypatch.setattr(hub, "seconds", lambda: at)
    first = dr.backup(home)
    second = dr.backup(home)
    third = dr.backup(home)
    assert not (vault / first["archive"]).exists()
    assert all(dr.verify(vault / row["archive"], key)["verified"] for row in (second, third))
    assert dr.tune(home, 10, 120)["keep"] == 120
    monkeypatch.setattr(hub, "seconds", lambda: at + 10)
    assert dr.tick(home)["created"]
    assert len(list(vault.iterdir())) == 4


def test_retention_skips_corrupt_and_unrelated_entries(ready):
    home, vault, key = ready
    original = vault / dr.backup(home)["archive"]
    second = vault / dr.backup(home)["archive"]
    file = second / "0"
    content = file.read_bytes()
    file.write_bytes(bytes([content[0] ^ 1]) + content[1:])
    foreign = vault / uuid4().hex
    foreign.mkdir()
    (foreign / "x").write_text("untouched", "utf8")
    third = dr.backup(home)
    assert third["warnings"] == 2
    assert dr.verify(original, key)["verified"] and (second / "0").exists()
    assert (foreign / "x").read_text("utf8") == "untouched"
    with pytest.raises(Problem):
        dr.verify(second, key)


def test_vault_replaced_wrong_owner_never_written(ready, tmp_path):
    home, vault, key = ready
    other = tmp_path / "other"
    saved = dr.backup(home)
    vault.rename(other)
    vault.mkdir()
    with pytest.raises(Problem, match="DR_VAULT"):
        dr.backup(home)
    assert not list(vault.iterdir())
    assert dr.verify(other / saved["archive"], key)["verified"]


def test_scheduler_and_manual_exclude_each_other(ready):
    home, vault, _ = ready
    with dr._exclusive(home), ThreadPoolExecutor(max_workers=2) as pool:
        manual = pool.submit(dr.backup, home)
        automatic = pool.submit(dr.tick, home)
        with pytest.raises(Problem, match="DR_BUSY"):
            manual.result()
        assert automatic.result()["busy"]
    assert len(list(vault.iterdir())) == 1
    assert dr.tick(home)["created"]


def test_partial_space_failure_preserves_previous(ready, monkeypatch):
    home, vault, key = ready
    previous = dr.backup(home)

    def full(*_):
        raise OSError("storage unavailable")

    monkeypatch.setattr(ar, "pack", full)
    with pytest.raises(Problem, match="DR_BACKUP"):
        dr.backup(home)
    assert dr.status(home)["archive"] == previous["archive"]
    assert all(p.name == "identity.lock" for p in (home / ".backup-work").iterdir())
    assert dr.verify(vault / previous["archive"], key)["verified"]


def test_rotation_in_progress_never_accepted(ready, monkeypatch):
    home, vault, _ = ready
    actual = ar.snapshot

    def change(*args):
        actual(*args)
        (home / "rotate.pending").write_text("rotation", "utf8")

    monkeypatch.setattr(ar, "snapshot", change)
    assert dr.tick(home)["error"] == "DR_ROTATING"
    assert len(list(vault.iterdir())) == 1
    with pytest.raises(Problem, match="DR_ROTATING"):
        dr.backup(home)


def test_online_backup_uses_committed_sqlite_snapshot(ready, tmp_path):
    home, vault, key = ready
    with hub.transaction(home) as c:
        c.execute("insert into hub_log values(123,'uncommitted','WH1','x')")
        record = dr.backup(home)
    target = tmp_path / "target"
    dr.restore(vault / record["archive"], key, target)
    with checks.database(target / hub.DB) as c:
        assert not c.execute("select * from hub_log where operation='uncommitted'").fetchone()
    with hub.transaction(home) as c:
        assert c.execute("select * from hub_log where operation='uncommitted'").fetchone()


@pytest.mark.parametrize(
    "change",
    ["index", "payload", "extra", "remove", "short", "foreign", "wrong-key", "wrong-id", "extra-byte"],
)
def test_modified_archives_rejected_before_restore(saved, tmp_path, change):
    _, archive, key = saved
    if change in ("index", "payload"):
        path = archive / ("index" if change == "index" else "0")
        data = bytearray(path.read_bytes())
        data[-1] ^= 1
        path.write_bytes(data)
    elif change == "extra":
        (archive / "extra").write_bytes(b"unexpected")
    elif change == "remove":
        (archive / "0").unlink()
    elif change == "short":
        (archive / "0").write_bytes(b"short")
    elif change == "foreign":
        other = tmp_path / "elsewhere"
        archive.rename(other)
        archive = other
    elif change == "wrong-id":
        new = archive.with_name(uuid4().hex)
        archive.rename(new)
        archive = new
    elif change == "wrong-key":
        key = tmp_path / "wrong"
        key.write_bytes(os.urandom(32))
    else:
        with (archive / "0").open("ab") as out:
            out.write(b"!")
    target = tmp_path / "never"
    with pytest.raises(Problem):
        dr.verify(archive, key)
    with pytest.raises(Problem):
        dr.restore(archive, key, target)
    assert not target.exists() and not list(tmp_path.glob(".wh1-restore-*"))


@pytest.mark.parametrize("field", ["name", "size", "id", "source", "revision"])
def test_authenticated_but_inconsistent_manifest_rejected(saved, field):
    _, archive, key = saved
    secret = key.read_bytes()
    context = ar.FORMAT + archive.name
    doc = ar.read(archive / "index", secret, context)
    if field == "name":
        doc["listing"][0][0] = "../elsewhere"
    elif field == "size":
        doc["listing"][0][1] += 1
    elif field == "id":
        doc["info"]["id"] = uuid4().hex
    elif field == "source":
        doc["info"]["fingerprint"] = "0" * 64
    elif field == "revision":
        doc["info"]["revision"] += 1
    ar.store(archive / "index", secret, context, doc)
    with pytest.raises(Problem):
        dr.verify(archive, key)


def test_restore_does_not_overwrite_or_use_unsafe_destination(saved, tmp_path):
    home, archive, key = saved
    original = hub.profile(home)
    for target in (home, archive / "staging", key, tmp_path / "absent" / "new"):
        with pytest.raises(Problem):
            dr.restore(archive, key, target)
    for address in ("0.0.0.0", "8.8.8.8", "localhost"):
        with pytest.raises(Problem, match="NET_ADDRESS"):
            dr.restore(archive, key, tmp_path / "bad", address)
    assert hub.profile(home) == original


@pytest.mark.parametrize(
    "case",
    ["offline", "review", "operator", "reason", "mismatch", "missing-marker", "altered-db", "wrong-tls"],
)
def test_recovery_cannot_be_activated_without_handover(staged, case):
    home, ident = staged
    args = dict(home=home, archive_id=ident, operator="supervisor", reason=REASON, **ACK)
    if case == "offline":
        args["source_offline"] = False
    elif case == "review":
        args["reconciled"] = False
    elif case == "operator":
        args["operator"] = "  "
    elif case == "reason":
        args["reason"] = "bad"
    elif case == "mismatch":
        args["archive_id"] = uuid4().hex
    elif case == "missing-marker":
        (home / dr.PENDING).unlink()
    elif case == "altered-db":
        with checks.database(home / hub.DB, write=True) as c:
            c.execute("insert into hub_log values(123,'unexpected','WH1','test')")
    else:
        (home / "server.pem").write_bytes(b"mismatch")
    with pytest.raises(Problem):
        dr.activate(**args)
    with pytest.raises(Problem, match="DR_ISOLATED"):
        hub.board(home)


def test_activation_crash_recovery_exact_retry(staged, monkeypatch):
    home, ident = staged
    unlink = Path.unlink

    def fail(path, *args, **kwargs):
        if path == home / dr.PENDING:
            raise OSError("interrupted")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as changed:
        changed.setattr(Path, "unlink", fail)
        with pytest.raises(OSError):
            activate(home, ident)
    with pytest.raises(Problem, match="DR_ISOLATED"):
        hub.board(home)
    with pytest.raises(Problem, match="DR_ACK"):
        dr.activate(home, ident, "different", REASON, **ACK)
    assert activate(home, ident)["activated"]
    with hub.transaction(home) as c:
        assert c.execute("select count(*) from hub_log where operation='activate'").fetchone()[0] == 1
    with pytest.raises(Problem):
        activate(home, ident)


def test_restore_chain_preserves_prior_audit(staged, tmp_path):
    home, ident = staged
    activate(home, ident)
    vault, key, target = (tmp_path / name for name in ("secondary", "escrow2", "replacement"))
    dr.configure(home, vault, key)
    newer = dr.tick(home)
    result = dr.restore(vault / newer["archive"], key, target)
    compare(target, vault, newer["archive"])
    activate(target, result["archive_id"])
    with hub.transaction(target) as c:
        rows = c.execute("select * from dr_recovery order by rowid").fetchall()
        assert [r["archive"] for r in rows] == [ident, newer["archive"]]
        assert rows[0]["destination"] == rows[1]["source"]
        assert all(r["activated"] and r["operator"] == "operator" for r in rows)


def _act(home, action, **data):
    return hub.board(
        home,
        "supervisor",
        dict(id=uuid4().hex, action=action, revision=hub.board(home)["revision"], **data),
    )


@pytest.mark.parametrize("stage", ["QUEUED", "LEASED", "CAPTURING", "RELEASED", "HOLD"])
def test_incomplete_task_is_never_automatically_released(ready, tmp_path, stage):
    home, vault, key = ready
    cfg = invite(home, tmp_path)
    first = register(home, cfg["ticket"])
    station = first["station"]

    def submit(seq, event=None):
        return hub.remote(
            home,
            "/v1/sync",
            first["token"],
            dict(station=station, device=first["device"], data=dict(beat(seq), event=event)),
        )

    with listening(home):
        submit(1)
        task = _act(home, "assign", station=station, parcel="RESTORE-01")["jobs"][0]
    if stage != "QUEUED":
        submit(2)
    if stage in {"CAPTURING", "RELEASED"}:
        op = "start" if stage == "CAPTURING" else "release"
        submit(3, dict(id=uuid4().hex, op=op, job=task["id"], at=hub.seconds(), proof=None))
    if stage == "HOLD":
        hub.revoke(home, station, first["device"])
    assert hub.board(home)["jobs"][0]["stage"] == stage
    old_invite = tmp_path / "other.invite"
    hub.issue(home, "RC-02", old_invite)
    archive = vault / dr.backup(home)["archive"]
    target = tmp_path / "target"
    saved = dr.restore(archive, key, target)
    assert saved["pending"] == 1 and not saved["receipts"]
    assert saved["isolated"]
    for call in (
        lambda: hub.board(target),
        lambda: hub.issue(target, station, tmp_path / "bad"),
        lambda: dr.configure(target, tmp_path / "external", tmp_path / "external-key"),
    ):
        with pytest.raises(Problem, match="DR_ISOLATED"):
            call()
    compare(target, vault, saved["archive_id"])
    activate(target, saved["archive_id"])
    assert not dr.status(target)["enabled"]
    with pytest.raises(Problem, match="NET_AUTH"):
        register(target, wire.load(old_invite)["ticket"], "RC-02")
    with pytest.raises(Problem, match="NET_AUTH"):
        hub.remote(
            target, "/v1/sync", first["token"], dict(station=station, device=first["device"], data=beat(4))
        )
    resumed = hub.board(target)
    assert resumed["jobs"][0]["stage"] == ("RELEASED" if stage == "RELEASED" else "HOLD")
    assert all(not row["device"] and not row["ready"] for row in resumed["stations"])
    invitation = tmp_path / "new.invite"
    hub.issue(target, station, invitation)
    token = wire.load(invitation)["ticket"]
    with pytest.raises(Problem, match="NET_CONFLICT"):
        hub.remote(target, "/v1/enroll", token, first)
    replacement = register(target, token)
    status = hub.remote(
        target,
        "/v1/sync",
        replacement["token"],
        dict(station=station, device=replacement["device"], data=beat()),
    )
    assert not status["job"]
    for alert in hub.board(target)["alerts"]:
        if not alert["closed"]:
            _act(target, "claim", alert=alert["id"])
            _act(target, "close", alert=alert["id"], reason=REASON)
    if stage != "RELEASED":
        _act(target, "review", job=task["id"], reason=REASON)
    assert _act(target, "resume", job=task["id"], reason=REASON)["jobs"][0]["stage"] == "QUEUED"


@pytest.mark.parametrize(
    "fault",
    ["missing-lane", "wrong-meta", "changed-index", "unknown-table", "unknown-view", "orphaned-device"],
)
def test_damaged_schema_or_active_binding_prevents_publication(ready, fault):
    home, vault, key = ready
    previous = dr.backup(home)
    statement = {
        "missing-lane": "delete from net_lane where station='ST-04'",
        "wrong-meta": "update hub_meta set fingerprint='bad'",
        "changed-index": "drop index net_one_job",
        "unknown-table": "create table unknown(name text)",
        "unknown-view": "create view unknown as select * from net_log",
        "orphaned-device": "update net_lane set device='unknown' where station='ST-03'",
    }[fault]
    with hub.transaction(home) as c:
        c.execute(statement)
    with pytest.raises(Problem):
        dr.backup(home)
    assert dr.status(home)["archive"] == previous["archive"]
    assert dr.verify(vault / previous["archive"], key)["verified"]


def test_live_receipt_and_media_offline_transfer(ready, tmp_path):
    home, vault, key = ready
    old = hub.profile(home)
    edge = tmp_path / "device"
    pairing = tmp_path / "pair"
    with process("server", home):
        wait(lambda: hub.board(home)["runtime"]["ready"])
        hub.issue(home, "ST-03", pairing)
        wire.enroll(edge, pairing)
        with node.station(edge) as agent:
            agent.sync()
            _act(home, "assign", station="ST-03", parcel="DR-LIVE-01")
            agent.sync()
            agent.act("start")
            agent.sync()
            agent.act("finish")
            receipt = agent.sync()["last_receipt"]
            result = dr.backup(home)
            assert result["receipts"] == 1 and not result["pending"]
            with hub.transaction(home) as c:
                proof = hub.verify(c, receipt)
            assert set(proof["media"]) == {"top", "side"}
        with hub.transaction(home) as c:
            c.execute("update hub_clip set raw=? where view='top'", (b"damaged",))
        with pytest.raises(Problem):
            dr.backup(home)
        assert dr.status(home)["archive"] == result["archive"]
    # Simulate separately transferring encrypted archive, reconciliation list and escrow key.
    separate = tmp_path / "disconnected"
    separate.mkdir()
    escrow = separate / "escrow"
    archive = separate / result["archive"]
    shutil.copyfile(key, escrow)
    shutil.copytree(vault / archive.name, archive)
    home.rename(tmp_path / "offline-primary")
    assert set(p.name for p in archive.iterdir()) == {"0", "index"}
    ciphertext = (archive / "0").read_bytes()
    assert b"SQLite format 3" not in ciphertext and receipt.encode() not in ciphertext
    assert dr.verify(archive, escrow)["receipts"] == 1
    target = separate / "target"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    result = dr.restore(archive, escrow, target, port=port)
    assert result["fingerprint"] != old["fingerprint"]
    with pytest.raises(Problem, match="DR_ISOLATED"):
        check(target)
    compare(target, vault, result["archive_id"])
    activate(target, result["archive_id"])
    dr.configure(target, separate / "vault", separate / "next.key")
    with process("server", target):
        wait(lambda: hub.board(target)["runtime"]["ready"])
        with hub.transaction(target) as c:
            assert hub.verify(c, receipt) == proof
            assert not c.execute("select * from hub_bind").fetchone()
        # Even routing the old credential to the new IP cannot pass the old TLS pin.
        bundle = wire.load(edge / "access.json")
        with pytest.raises(Problem, match="NET_TLS"):
            wire._call(dict(bundle, port=port), "/v1/sync", bundle["token"], {})
        replacement = tmp_path / "new-edge"
        new_invite = tmp_path / "replacement.invite"
        hub.issue(target, "ST-03", new_invite)
        wire.enroll(replacement, new_invite)
        with node.station(replacement) as unit:
            assert not unit.sync()["job"]


def test_archive_cli_handles_errors_without_key_material(source, tmp_path, monkeypatch, capsys):
    home, vault, key = source

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["utility", *map(str, args)])
        rc = dr.main()
        out = capsys.readouterr()
        assert str(key) not in out.out + out.err
        return rc, out

    assert run("configure", "--home", home, "--vault", vault, "--key", key)[0] == 0
    rc, out = run("backup", "--home", home)
    assert not rc
    ident = json.loads(out.out)["archive"]
    assert run("verify", "--archive", vault / ident, "--key", key)[0] == 0
    target = tmp_path / "destination"
    assert run("restore", "--home", target, "--archive", vault / ident, "--key", key)[0] == 0
    args = ["activate", "--home", target, "--archive-id", ident, "--operator", "lead", "--reason", REASON]
    with pytest.raises(SystemExit):
        run(*args)
    capsys.readouterr()
    compare(target, vault, ident)
    assert run(*args, "--source-offline", "--reconciled")[0] == 0
    rc, out = run("restore", "--home", target, "--archive", vault / ident, "--key", key)
    assert rc == 2 and "DR_TARGET" in out.err

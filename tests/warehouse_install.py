"""WH1 rehearsal. All data lives in a disposable account directory."""

import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from pilot import delivery as app
from pilot import delivery_ops_field as field
from pilot import delivery_ops_probe as probe
from pilot import dr_archive, net_hub, net_wire
from pilot.delivery_wizard_field import FieldWindow
from tools.dr_soak import port


@pytest.fixture(autouse=True)
def account(tmp_path, monkeypatch):
    root = tmp_path / "仓库演练 甲"
    root.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(root))


def interrupt(*args, **kwargs):
    raise OSError("模拟写入中断")


@pytest.mark.parametrize("member", ["Escrow.key", "Copies", "Ledger", "Hub"])
def test_resume_after_each_publication_boundary(member, monkeypatch):
    number = port()
    stage = app._staging()
    rename = Path.rename

    def pause(source, target):
        if source == stage / member:
            interrupt()
        return rename(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", pause)
        with pytest.raises(ValueError):
            app.deploy("hub", port=number)
    assert app.profile() is None and not app.stores()["hub"].exists()
    saved = net_hub.profile(stage / "Hub")
    assert app.pending_setup() == dict(role="hub", host="127.0.0.1", port=str(number))
    original = (stage if member == "Escrow.key" else app.settings()) / "Escrow.key"
    key = original.read_bytes()
    assert not app.check("desk")["ok"]
    assert not app.check("hub", port=number - 1)["ok"]
    deployed = app.deploy("hub", port=number)
    home = Path(deployed["hub"])
    assert net_hub.profile(home) == saved
    assert (app.settings() / "Escrow.key").read_bytes() == key
    assert dr_archive.witness(home)["sequence"] == 1 and not stage.exists()


def test_failure_before_backup_policy_publication_can_retry(monkeypatch):
    number = port()
    configure = dr_archive.configure

    def fail(*args, **kwargs):
        configure(*args, **kwargs)
        interrupt()

    with monkeypatch.context() as patch:
        patch.setattr(dr_archive, "configure", fail)
        with pytest.raises(ValueError):
            app.deploy("hub", port=number)
    assert not (app.settings() / "Escrow.key").exists()
    assert not app.stores()["hub"].exists()
    assert app.deploy("hub", port=number)["port"] == number


def test_unconfirmed_enrollment_reissued_for_same_device_only(tmp_path, monkeypatch):
    hub = tmp_path / "主机"
    net_hub.initialize(hub, port=port())
    first, wrong, replacement = (tmp_path / f"{n}.json" for n in range(3))
    net_hub.issue(hub, "ST-03", first)
    monkeypatch.setattr(net_wire, "_call", interrupt)
    with pytest.raises(ValueError):
        app.deploy("node", bundle=first)
    assert not app.check("desk")["ok"]
    node = app.stores()["node"]
    pending = node / "enrolling.json"
    saved = net_wire.load(pending)
    assert app.pending_setup() == dict(role="node", bound=False)
    net_hub.issue(hub, "ST-04", wrong)
    with pytest.raises(ValueError):
        app.deploy("node", bundle=wrong)
    assert net_wire.load(pending) == saved
    net_hub.issue(hub, "ST-03", replacement)
    monkeypatch.setattr(
        net_wire, "_call", lambda row, route, token, payload: net_hub.remote(hub, route, token, payload)
    )
    assert app.deploy("node", bundle=replacement)["role"] == "node"
    current = net_wire.load(node / "access.json")
    assert current["invitation"] != saved["invitation"] and not pending.exists()
    assert current == {**saved, "invitation": current["invitation"]}


def test_finish_local_setup_after_remote_registration(tmp_path, monkeypatch):
    hub = tmp_path / "central"
    net_hub.initialize(hub, port=port())
    ticket = tmp_path / "pair.json"
    net_hub.issue(hub, "ST-03", ticket)
    monkeypatch.setattr(
        net_wire, "_call", lambda row, route, token, payload: net_hub.remote(hub, route, token, payload)
    )
    net_wire.enroll(app.stores()["node"], ticket)
    initial = net_wire.identity(app.stores()["node"])
    assert app.pending_setup() == dict(role="node", station="ST-03", bound=True)
    monkeypatch.setattr(net_wire, "_call", interrupt)
    assert app.deploy("node")["role"] == "node"
    assert app.pending_setup() == {}
    assert net_wire.identity(app.stores()["node"]) == initial


def test_interrupted_ledger_creation_is_retryable(tmp_path, monkeypatch):
    home = tmp_path / "复核"
    with monkeypatch.context() as patch:
        patch.setattr(field.ar, "store", interrupt)
        with pytest.raises(field.Invalid):
            field.field_init(home)
    assert not home.exists()
    assert field.field_init(home) == field.field_status(home)


def test_edit_scans_unrelated_files_once_and_detects_changed_original(tmp_path, monkeypatch):
    home = tmp_path / "复核"
    field.field_init(home)
    earlier, current = tmp_path / "A", tmp_path / "B"
    earlier.write_bytes(b"one")
    current.write_bytes(b"two")
    metadata = dict(
        operator="甲", observation="已记录", passed=True, shift="早班", device="模拟", target="演练"
    )
    field.record(home, "DP01", evidence=earlier, **metadata)
    hashfile = field.ar.hashfile
    reads = []

    def count(path):
        reads.append(path)
        return hashfile(path)

    monkeypatch.setattr(field.ar, "hashfile", count)
    earlier.write_bytes(b"changed")
    report = field.record(home, "DP02", evidence=current, **metadata)
    assert reads.count(earlier) == 1
    assert not report["cases"][0]["intact"]
    current.write_bytes(b"changed")
    with pytest.raises(field.Invalid):
        field.review(home, "DP02", reviewer="乙", approved=True, note="复核", expected=report["cases"][1])
    with pytest.raises(field.Invalid):
        field.export(home, tmp_path / "out.zip")


@pytest.mark.parametrize("change", ["empty", "partial", "repeated", "unknown", "skip", "time", "flag"])
def test_prevent_incomplete_diagnostic_package_from_reporting_success(tmp_path, change):
    data = probe.diagnose(node=tmp_path)
    checks = data["checks"]
    if change == "empty":
        checks.clear()
    if change == "partial":
        checks.pop()
    if change == "repeated":
        checks.append(checks[-1])
    if change == "unknown":
        checks[-1]["status"] = "unknown"
    if change == "skip":
        checks[-1]["status"] = "SKIP"
    if change == "time":
        data["at"] = "2024-02-28"
    if change == "flag":
        data["new_field"] = True
    data["ok"] = probe._okay(checks)
    file = tmp_path / "diagnose.zip"
    checksum = field.write_zip(file, probe._bundle(data))
    with pytest.raises(field.Invalid):
        probe.verify(file, checksum)


@pytest.mark.parametrize("subject", ["diagnostics", "field"])
def test_package_digest_is_independent_from_outcome(tmp_path, subject):
    package = tmp_path / "review.zip"
    if subject == "diagnostics":
        sha = probe.diagnose(business=tmp_path / "absent", out=package)["package_sha256"]
        message = "诊断有故障"
    else:
        home = tmp_path / "模拟"
        field.field_init(home)
        sha = field.export(home, package)["package_sha256"]
        message = "验收未完成"
    view = SimpleNamespace(
        vars={
            "file": SimpleNamespace(get=lambda: str(package)),
            "expect": SimpleNamespace(get=lambda: sha),
        },
        run=lambda _, operation, show: show(operation()),
        notice=Mock(),
        ops=probe,
    )
    FieldWindow.verify_package(view)
    text, alert = view.notice.call_args.args
    assert alert and "内容与摘要一致" in text and message in text and "未授权投产" in text


@pytest.mark.parametrize("case", ["valid", "wrong-install", "wrong-station", "foreign-accounts"])
def test_diagnostics_recognize_local_stores(tmp_path, case):
    from pilot import accounts, persist_identity
    from pilot.persist_pg_schema import VERSION

    key = bytes(range(32))
    generation = "d" * 32
    control = dict(
        format=1,
        version=VERSION,
        install="install_1",
        active=generation,
        clean=True,
        pending="",
        backups=[],
        last_auto="",
        last_error="",
    )
    (tmp_path / "storage.key").write_bytes(key)
    field.ar.store(tmp_path / "storage.bin", key, "control-v1", control)
    active = tmp_path / "generations" / generation
    pg = active / "pg"
    (pg / "data").mkdir(parents=True)
    (pg / "data" / "PG_VERSION").write_bytes(b"16")
    (pg / "cluster.json").write_bytes(field.ar.encode(dict(major="16", system_identifier="local")))
    (active / "business").mkdir()
    with closing(sqlite3.connect(tmp_path / "accounts.sqlite3")) as db, db:
        if case == "foreign-accounts":
            db.execute("create table logs(id)")
        else:
            for sql in accounts._SCHEMA:
                db.execute(sql)
            db.execute(persist_identity._FORMAT)
            db.execute("pragma user_version=1")
            db.execute(
                "insert into storage_format values(1,?,1,?)",
                ("other" if case == "wrong-install" else "install_1", field.stamp()),
            )
    with closing(sqlite3.connect(active / "business" / "station.sqlite3")) as db:
        db.execute(
            "create table local_session(id)"
            if case == "wrong-station"
            else "create table local_session(tenant,station,evidence_id,state)"
        )
    out = tmp_path.parent / (tmp_path.name + ".zip")
    result = probe.diagnose(business=tmp_path, out=out)
    assert result["ok"] == (case == "valid")
    assert probe.verify(out, result["package_sha256"])["ok"] == result["ok"]


@pytest.mark.parametrize("busy", [False, True])
def test_atomic_diagnostics_after_read_race(tmp_path, monkeypatch, busy):
    file = tmp_path / "demo.db"
    with closing(sqlite3.connect(file)) as db:
        db.execute("create table demo(value)")
    attempts = []
    original = probe._stat

    def racing(f):
        value = original(f)
        if f == file:
            attempts.append(1)
            if len(attempts) % 2 == 0 and (busy or len(attempts) == 2):
                return (0, 1, 2)
        return value

    def inspect(path, add):
        with probe._readonly(path) as db:
            assert db.execute("select count(*) from demo").fetchone()[0] == 0
            add("hub-work", "队列", "PASS", "已读")
        add("hub-cert", "证书", "PASS", "有效")

    monkeypatch.setattr(probe, "_stat", racing)
    rows = []

    def collect(*row):
        rows.append(row[0])

    if busy:
        with pytest.raises(probe.SnapshotChanged):
            probe._sample(inspect, file, collect)
        assert not rows
    else:
        probe._sample(inspect, file, collect)
        assert rows == ["hub-work", "hub-cert"]
    assert len(attempts) == (8 if busy else 4)


def test_never_retry_invalid_database():
    fn = Mock(side_effect=sqlite3.OperationalError("invalid schema"))
    with pytest.raises(sqlite3.OperationalError):
        probe._sample(fn, None, Mock())
    assert fn.call_count == 1

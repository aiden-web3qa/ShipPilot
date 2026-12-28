"""Offline setup, preservation of sealed work, deployment, and read-only diagnostics."""

import json
import socket
import sys
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from zipfile import ZipFile

import pytest

from pilot import delivery as app
from pilot import delivery_install as slots
from pilot import delivery_ops as ops
from pilot import dr_archive, net_hub, net_node
from pilot.persist_service import locked
from tools import delivery_runtime as runtime
from tools.dr_soak import action, listening, port


@pytest.fixture
def appdata(tmp_path, monkeypatch):
    folder = tmp_path / "模拟 用户"
    folder.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(folder))
    return folder


def statuses(report):
    return {r["id"]: r["status"] for r in report["checks"]}


@pytest.mark.parametrize(
    "label",
    [
        "",
        "1",
        "01.2.3",
        "12.",
        "v1.2.3",
        "1.0.0\n",
        "1.1.10-beta",
        "../1",
        "1.0001.2",
        "10000.0.0",
        None,
        False,
    ],
)
def test_invalid_release(label):
    with pytest.raises(ValueError):
        slots.number(label)


@pytest.mark.parametrize(
    "path", ["../foo", "a/../key", "c:/tmp", "aux.txt", "a./b", "b ", "bad?", "a:b", "//host/store/name"]
)
def test_reject_unsafe_inputs(path):
    with pytest.raises(ValueError):
        runtime.safe(Path(path))


@pytest.mark.parametrize(
    "s", ["lib>=1.0", "crypto==1\ncrypto==1", "-r elsewhere", "pyserial==2.1", "a @ git+repo"]
)
def test_lock_required(s):
    with pytest.raises(ValueError):
        runtime.locked(s)


def test_exact_runtime():
    selected = runtime.locked(Path("requirements.lock").read_text("utf8"))
    assert selected["pyserial"] == "3.5" and selected["fastapi"] and "pytest" not in selected


@pytest.mark.parametrize(
    "bad", ["8.8.8.8", "::1", "localhost", "127.0.0.1 ", "https://example.com", "0.0.0.0"]
)
def test_disallow_public_binding(appdata, bad):
    assert statuses(app.check("hub", bad))["address"] == "FAIL"
    assert not app.profile()


@pytest.mark.parametrize("bad", [False, 0, 1023, -1, "8765", 65536, 8000.0])
def test_port(appdata, bad):
    with pytest.raises(ValueError):
        app.deploy("hub", port=bad)
    assert not app.profile()


def test_port_conflict(appdata):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        assert not app.check("hub", port=s.getsockname()[1])["ok"]


def test_desktop(appdata, monkeypatch):
    assert app.profile() is None
    report = app.check()
    assert report["ok"] and statuses(report)["hardware"] == "WARN"
    profile = app.deploy()
    assert profile == app.profile() and profile["business"] == str(appdata / "ShipPilot")
    assert not Path(profile["business"]).exists()
    with pytest.raises(ValueError):
        app.deploy()
    with pytest.raises(ValueError):
        app.launch("hub")
    spawn = Mock()
    monkeypatch.setattr(app.subprocess, "Popen", spawn)
    monkeypatch.setenv("SHIP_HUB_HOME", "bad")
    app.launch()
    assert spawn.call_args.args[0][-2:] == ["pilot", "--open"]
    assert "SHIP_HUB_HOME" not in spawn.call_args.kwargs["env"]


@pytest.mark.parametrize("kind", ["unknown", "node"])
def test_missing_role_or_invitation(appdata, kind):
    assert not app.check(kind)["ok"]
    with pytest.raises(ValueError):
        app.deploy(kind)
    assert not app.profile()


def test_disk_short(appdata, monkeypatch):
    monkeypatch.setattr(app.shutil, "disk_usage", lambda _: SimpleNamespace(free=300))
    assert statuses(app.check())["free"] == "FAIL"
    with pytest.raises(ValueError):
        app.deploy()
    assert not app.profile()


def test_broken_configuration(appdata):
    app.deploy()
    app._profile_path().write_text("{}", "utf8")
    with pytest.raises(ValueError):
        app.profile()
    with pytest.raises(ValueError):
        app.deploy()
    assert app._profile_path().read_text("utf8") == "{}"


def test_interrupt_after_policy(appdata, monkeypatch):
    listen = port()
    with monkeypatch.context() as m:
        m.setattr(dr_archive, "backup", Mock(side_effect=OSError()))
        with pytest.raises(ValueError):
            app.deploy("hub", port=listen)
    assert not app.profile()
    key = app.settings() / "Escrow.key"
    before = slots.digest(key)
    with pytest.raises(ValueError):
        app.deploy("hub", port=port())
    p = app.deploy("hub", port=listen)
    assert before == slots.digest(key)
    home = Path(p["hub"])
    assert dr_archive.status(home)["last_success"] > 0
    with ExitStack() as held:
        point = slots.snapshot(held)
        assert (app.settings() / "Points" / point / "hub" / "server.pem").exists()


@pytest.mark.parametrize("bad", ["bad", "{}", '{"warehouse":"WH1"}', "private", "[]"])
def test_bad_bundle(appdata, bad):
    f = appdata / "invitation.json"
    f.write_text(bad, "utf8")
    assert not app.check("node", bundle=str(f))["ok"]
    with pytest.raises(ValueError):
        app.deploy("node", bundle=str(f))
    assert not app.profile()


def test_node_lifecycle_and_busy_upgrade(appdata, tmp_path):
    central = tmp_path / "hub"
    net_hub.initialize(central, port=port())
    dr_archive.configure(central, tmp_path / "vault", tmp_path / "key")
    with listening(central):
        invitation = tmp_path / "invite.json"
        net_hub.issue(central, "ST-03", invitation)
        result = app.deploy("node", bundle=str(invitation))
        node = Path(result["node"])
        assert app.profile()["node"] == str(node) and app.check("node")["ok"]
        with net_node.station(node) as client:
            client.sync()
            action(central, "assign", station="ST-03", parcel="DL-KEEP-001")
            assert client.sync()["job"]
            client.act("start")
            with pytest.raises(ValueError), ExitStack() as held:
                slots.snapshot(held)
        with pytest.raises(ValueError, match="封存"), ExitStack() as held:
            slots.snapshot(held)
        with net_node.station(node) as client:
            client.act("finish")
            assert client.status()["pending"] == 2
        with ExitStack() as held:
            tag = slots.snapshot(held)
            point = app.settings() / "Points" / tag
            inventory = json.loads((point / "inventory.json").read_bytes())
            assert inventory["pending"] == 2
            assert all(slots.digest(point / k) == v for k, v in inventory["files"].items())
        view = ops.diagnose(hub=central, node=node)
        assert statuses(view)["node-queue"] == "WARN" and statuses(view)["binding"] == "PASS"
        with net_node.station(node) as client:
            for _ in range(3):
                client.sync()
            assert client.status()["pending"] == 0 and client.status()["last_receipt"]
        net_hub.revoke(central, "ST-03", client.status()["device"])
        assert statuses(ops.diagnose(hub=central, node=node))["binding"] == "FAIL"


@pytest.fixture
def slot(appdata, tmp_path, monkeypatch):
    root = tmp_path / "app"
    root.mkdir()
    monkeypatch.setattr(slots, "_verify", lambda root, version: root / "releases" / version)
    monkeypatch.setattr(slots, "smoke", Mock())
    slots.activate(root, "1.0.0")
    return root


def test_switch_and_rollback(slot):
    assert slots.channel(slot)["current"] == "1.0.0"
    slots.activate(slot, "1.0.2")
    assert slots.channel(slot)["previous"] == "1.0.0"
    slots.activate(slot, "1.0.0", True)
    assert slots.channel(slot)["current"] == "1.0.0"
    with pytest.raises(ValueError):
        slots.activate(slot, "1.0.1")
    assert slots.activate(slot, "1.0.2")["previous"] == "1.0.0"


@pytest.mark.parametrize("error", ["smoke", "_verify", "snapshot"])
def test_trial_failed(slot, error, monkeypatch):
    monkeypatch.setattr(slots, error, Mock(side_effect=ValueError("故障")))
    with pytest.raises(ValueError):
        slots.activate(slot, "1.0.3")
    assert slots.channel(slot)["current"] == "1.0.0"


def test_rollback_keeps_new_data(slot, monkeypatch):
    home = slots.stores()["business"]
    home.mkdir()
    monkeypatch.setattr(slots, "_idle", lambda *x: 0)
    f = home / "queue"
    f.write_bytes(b"first")
    slots.activate(slot, "2.0.0")
    f.write_bytes(b"first second")
    slots.activate(slot, "1.0.0", True)
    assert f.read_bytes() == b"first second"
    assert len(list((slots.settings() / "Points").glob("*/inventory.json"))) == 2


def test_no_downgrade(slot):
    with pytest.raises(ValueError):
        slots.activate(slot, "0.9.9")


def test_busy(slot):
    with locked(app.settings()), pytest.raises(ValueError):
        slots.activate(slot, "1.0.2")
    assert slots.channel(slot)["current"] == "1.0.0"


def test_failed_snapshot(slot):
    business = slots.stores()["business"]
    business.mkdir()
    (business / "unrecognized").touch()
    with pytest.raises(ValueError):
        slots.activate(slot, "1.0.2")
    assert slots.channel(slot)["current"] == "1.0.0"


@pytest.mark.parametrize("key", ["current", "previous", "format", "maximum"])
def test_corrupt_pointer(slot, key):
    data = slots.channel(slot)
    data[key] = "../elsewhere"
    (slot / "channel.json").write_text(json.dumps(data), "utf8")
    with pytest.raises(ValueError):
        slots.channel(slot)


def test_foreign_source(appdata):
    assert app.version()["current"] == "源码"
    with pytest.raises(ValueError):
        app.rollback()


def test_busy_or_old_gui(slot, monkeypatch):
    monkeypatch.setattr(slots, "BASE", slot / "releases" / "1.0.0")
    assert slots.version()["current"] == "1.0.0"
    slots.activate(slot, "1.0.1")
    with pytest.raises(ValueError):
        slots.version()


@pytest.mark.parametrize("source", ["hub", "node", "business"])
def test_missing_location(tmp_path, source):
    folder = tmp_path / "never-created"
    view = ops.diagnose(**{source: folder})
    assert not view["ok"] and not folder.exists() and statuses(view)[source] == "FAIL"


@pytest.mark.parametrize("source", ["hub", "node", "business"])
def test_broken_data(tmp_path, source):
    view = ops.diagnose(**{source: tmp_path})
    assert not view["ok"]
    assert not list(tmp_path.iterdir())


def test_zip_and_redaction(appdata, tmp_path):
    home = Path(app.deploy("hub", port=port())["hub"])
    secrets = [str(home), str(appdata), net_hub.profile(home)["fingerprint"], "BEGIN PRIVATE KEY"]
    out = tmp_path / "checks.zip"
    with listening(home):
        result = ops.diagnose(hub=home, out=out)
        assert result["ok"], result
        assert statuses(result)["hub-runtime"] == "PASS"
    with ZipFile(out) as f:
        for data in f.namelist():
            contents = f.read(data).decode("utf8")
            assert all(x not in contents for x in secrets)
    assert ops.verify(out, result["package_sha256"])["kind"] == "diagnostics"
    with pytest.raises(ValueError):
        ops.verify(out, "0" * 64)
    with pytest.raises(ValueError):
        ops.diagnose(hub=home, out=out)
    with pytest.raises(ValueError):
        ops.diagnose(hub=home, out=home / "report.zip")
    (app.settings() / "Escrow.key").rename(appdata / "held")
    assert not ops.diagnose(hub=home)["ok"]


def test_cli_exit_code(appdata, capsys, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["delivery", "check", "--role", "node"])
    assert app.main() == 3
    assert json.loads(capsys.readouterr().out)["ok"] is False
    assert ops.main(["diagnose", "--node", str(appdata)]) == 3
    assert ops.main(["diagnose"]) == 2


def test_hub_invite_and_running_port(appdata, tmp_path):
    address = port()
    cfg = app.deploy("hub", port=address)
    dest = tmp_path / "bundle.json"
    with listening(Path(cfg["hub"])):
        assert app.check("hub", port=address)["ok"]
        assert app.invite("RC-03", dest) > 0
        original = dest.read_bytes()
        assert json.loads(original)["station"] == "RC-03"
        for out in (dest, app.settings() / "ticket.json", tmp_path / "out.txt"):
            with pytest.raises(ValueError):
                app.invite("RC-03", out)
        assert dest.read_bytes() == original


def test_invite_only_on_hub(appdata):
    app.deploy()
    with pytest.raises(ValueError):
        app.invite("ST-03", appdata / "bundle.json")

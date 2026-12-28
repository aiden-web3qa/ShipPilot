"""Drive actual Tk commands under an invisible window. Never launch real OS services."""

import time
import tkinter as tk
from threading import Event
from tkinter import filedialog, messagebox
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from pilot import delivery_ops as ops
from pilot.delivery_wizard import Wizard, options
from pilot.delivery_wizard_ui import problem


def result(status="PASS"):
    return dict(
        ok=status != "FAIL", checks=[dict(id="files", label="程序组件", status=status, detail="临时检查")]
    )


def profile(role):
    return dict(
        role=role,
        business="" if role == "node" else "业务",
        hub="中央" if role == "hub" else "",
        node="工位" if role == "node" else "",
        host="" if role == "desk" else "127.0.0.1",
        port=8743,
        version="1.2.3",
        root="应用",
    )


@pytest.fixture(scope="module")
def interpreter():
    application = tk.Tk()
    application.withdraw()
    yield application
    application.destroy()


@pytest.fixture
def ui(monkeypatch, interpreter):
    root = tk.Toplevel(interpreter)
    root.withdraw()
    errors = []
    api = SimpleNamespace(
        profile=Mock(return_value=None),
        version=Mock(return_value=dict(current="1.2.3", previous="1.2.2", root="应用")),
        check=Mock(return_value=result()),
        deploy=Mock(side_effect=lambda **kw: profile(kw["role"])),
        launch=Mock(),
        rollback=Mock(),
    )
    app = Wizard(root, api, ops)
    interpreter.report_callback_exception = lambda _, exc, __: errors.append(exc)
    for dialog in ("askdirectory", "askopenfilename", "asksaveasfilename"):
        monkeypatch.setattr(filedialog, dialog, lambda **_: "")
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: False)
    root.update()
    try:
        yield app
    finally:
        settle(app)
        app.vars.clear()
        root.destroy()
        assert not errors


def settle(ui):
    deadline = time.monotonic() + 25
    ui.tk.update()
    while ui.busy:
        assert time.monotonic() < deadline, "busy state did not clear"
        ui.tk.update()
        time.sleep(0.005)
    ui.tk.update_idletasks()


def click(ui, *keys):
    for key in keys:
        button = ui.nav[key] if key in ui.nav else ui.actions[key]
        assert button["state"] == "normal", key
        button.invoke()
        settle(ui)


@pytest.mark.parametrize("role", ("desk", "hub", "node"))
def test_role_planning_deployment_and_recheck(ui, role):
    click(ui, "role_" + role)
    if role == "node":
        ui.vars["bundle"].set("配对.json")
    click(ui, "check", "confirm")
    ui.api.deploy.assert_not_called()
    click(ui, "deploy")
    assert ui.saved["role"] == role
    ui.api.deploy.assert_called_once_with(**ui.api.check.call_args.kwargs)
    click(ui, "launch")
    ui.api.launch.assert_called_once_with()
    if role == "hub":
        click(ui, "supervisor")
        ui.api.launch.assert_called_with("desk")
    ui.api.profile.return_value = ui.saved
    click(ui, "start", "check")
    assert "confirm" not in ui.actions and "deploy" not in ui.actions
    click(ui, "back")
    assert "launch" in ui.actions


@pytest.mark.parametrize(
    "port", ("", "0", "1", "1023", "65536", "１２３４", "0x400", "10000000000000000", "-1500")
)
def test_host_port_validation(port):
    with pytest.raises(ValueError):
        options("hub", "127.0.0.1", port, "")


@pytest.mark.parametrize("role", ("hub", "node", "unknown"))
def test_missing_role_fields(role):
    with pytest.raises(ValueError):
        options(role, "", "8743", "")


def test_role_fields_preserved_without_cross_role_arguments(ui):
    click(ui, "role_hub")
    ui.vars["host"].set("192.168.66.88")
    click(ui, "role_node", "bundle_pick", "check")
    assert "配对文件" in ui.status["text"]
    click(ui, "role_hub")
    assert ui.vars["host"].get() == "192.168.66.88"
    click(ui, "role_desk", "check")
    ui.api.check.assert_called_once_with(role="desk")


def test_invalid_profile_disallows_replacement(ui):
    ui.api.profile.side_effect = ValueError("数据损坏。")
    click(ui, "start")
    assert "check" not in ui.actions and not ui.trusted
    ui.api.profile.side_effect = None
    click(ui, "retry")
    assert ui.trusted and "check" in ui.actions


@pytest.mark.parametrize(
    "bad",
    [result("FAIL"), dict(ok=False, checks=[]), dict(ok=True, checks=[]), dict(result("FAIL"), ok=True)],
)
def test_check_failures_block_deploy(ui, bad):
    ui.api.check.return_value = bad
    click(ui, "check")
    assert "confirm" not in ui.actions
    ui.api.check.return_value = result("WARN")
    click(ui, "retry", "confirm", "back")
    ui.api.deploy.assert_not_called()


def test_failed_deploy_retries_without_claiming_success(ui):
    ui.api.deploy.side_effect = ValueError("邀请已失效。")
    click(ui, "check", "confirm", "deploy")
    assert not ui.saved and "邀请已失效" in ui.status["text"]
    click(ui, "back")
    assert "check" in ui.actions


def test_pending_task_disables_navigation_and_reentry(ui):
    release = Event()
    ui.api.check.side_effect = lambda **_: result() if release.wait(5) else result("FAIL")
    ui.actions["check"].invoke()
    try:
        ui.actions["check"].invoke()
        ui.nav["field"].invoke()
        ui.close()
        assert ui.busy and ui.nav["start"]["state"] == "disabled"
        assert "操作进行中" in ui.status["text"]
    finally:
        release.set()
    settle(ui)
    assert "confirm" in ui.actions and ui.api.check.call_count == 1


def test_version_switch_requires_confirmation_and_fresh_version(ui, monkeypatch):
    click(ui, "version", "rollback")
    ui.api.rollback.assert_not_called()
    monkeypatch.setattr(messagebox, "askyesno", lambda *a, **k: True)
    ui.api.version.return_value = dict(current="1.2.4", previous="1.2.3", root="应用")
    click(ui, "rollback")
    ui.api.rollback.assert_not_called()
    ui.api.rollback.side_effect = ValueError("工作台仍在运行。")
    click(ui, "rollback")
    assert not ui.closed_version and "仍在运行" in ui.status["text"]
    ui.api.rollback.side_effect = None
    click(ui, "rollback")
    assert ui.closed_version
    assert set(ui.actions) == {"close"}
    assert all(b["state"] == "disabled" for b in ui.nav.values())


def test_no_previous_version(ui):
    ui.api.version.return_value["previous"] = ""
    click(ui, "version")
    assert "rollback" not in ui.actions


def test_live_acceptance_requires_confirmation(ui, monkeypatch, tmp_path):
    choose = Mock(return_value=str(tmp_path))
    monkeypatch.setattr(filedialog, "askdirectory", choose)
    click(ui, "field")
    assert ui.vars["mode"].get() == "demo"
    ui.vars["mode"].set("site")
    click(ui, "new_field")
    choose.assert_not_called()
    assert not list(tmp_path.iterdir())


def start_demo(ui, monkeypatch, where):
    monkeypatch.setattr(filedialog, "askdirectory", lambda **_: str(where))
    click(ui, "field", "new_field")
    assert ui.report["simulated"] and not ui.report["ready"]
    assert len(ui.report["cases"]) == 21


def record(ui, where):
    raw = where / "原件.txt"
    raw.write_text("simulated", encoding="utf8")
    click(ui, "DP01", "record", "submit")
    assert "补全" in ui.status["text"]
    for k, v in {
        "operator": "甲",
        "device": "模拟设备",
        "shift": "模拟早班",
        "target": "可启动",
        "observation": "已启动",
        "evidence": str(raw),
        "passed": "yes",
    }.items():
        ui.vars[k].set(v)
    click(ui, "submit", "DP01")
    assert "review" in ui.actions


def test_two_person_field_roundtrip(ui, tmp_path, monkeypatch):
    start_demo(ui, monkeypatch, tmp_path)
    record(ui, tmp_path)
    ui.vars["reviewer"].set("甲")
    ui.vars["note"].set("与原件相符")
    ui.vars["approved"].set("yes")
    click(ui, "review")
    assert "review" in ui.actions
    ui.vars["reviewer"].set("乙")
    click(ui, "review")
    assert ui.report["cases"][0]["status"] == "PASS"
    assert not ui.report["ready"] and not ui.report["field_signed"]
    click(ui, "DR15")
    assert "record" not in ui.actions
    click(ui, "back")
    old = ui.field_home
    click(ui, "switch")
    monkeypatch.setattr(filedialog, "askdirectory", lambda **_: str(old))
    click(ui, "open_field")
    assert ui.report["cases"][0]["status"] == "PASS"


def test_evidence_change_requires_recheck(ui, tmp_path, monkeypatch):
    start_demo(ui, monkeypatch, tmp_path)
    record(ui, tmp_path)
    (tmp_path / "原件.txt").write_text("replaced", encoding="utf8")
    ui.vars["reviewer"].set("乙")
    ui.vars["note"].set("待核实")
    ui.vars["approved"].set("yes")
    click(ui, "review")
    assert "review" in ui.actions
    click(ui, "back")
    assert ui.report["cases"][0]["intact"] is False


@pytest.mark.parametrize("kind", ("field", "diagnostic"))
def test_export_verify_and_reject_changed_hash(ui, tmp_path, monkeypatch, kind):
    output = tmp_path / "交接包.zip"
    monkeypatch.setattr(filedialog, "asksaveasfilename", lambda **_: str(output))
    if kind == "field":
        start_demo(ui, monkeypatch, tmp_path)
    else:
        ui.api.profile.return_value = dict(profile("desk"), business=str(tmp_path / "no_business_yet"))
        click(ui, "start", "health", "diagnose")
    click(ui, "export")
    sha = ui.vars["hash"].get()
    assert output.is_file() and len(sha) == 64
    click(ui, "health", "verify")
    ui.vars["file"].set(str(output))
    ui.vars["expect"].set("0" * 64)
    click(ui, "verify_run")
    assert "内容与摘要一致" not in ui.status["text"]
    ui.vars["expect"].set(sha)
    click(ui, "verify_run")
    assert "内容与摘要一致" in ui.status["text"]


@pytest.mark.parametrize("exc", [PermissionError("secret"), OSError("secret"), RuntimeError("secret")])
def test_unknown_details_not_exposed(exc):
    assert "secret" not in problem(exc)


def test_pairing_from_hub(ui, tmp_path, monkeypatch):
    ui.api.profile.return_value = profile("hub")
    ui.api.invite = Mock(return_value=int(time.time()) + 120)
    dest = str(tmp_path / "pair.json")
    monkeypatch.setattr(filedialog, "asksaveasfilename", lambda **kw: dest)
    click(ui, "start", "invite")
    ui.vars["station"].set("RC-02")
    click(ui, "save_invite")
    ui.api.invite.assert_called_once_with("RC-02", dest)
    assert "RC-02" in ui.status["text"]

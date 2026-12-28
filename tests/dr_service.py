"""Exercise the native adapter through in-memory SCM calls. No service is created."""

import ctypes as ct
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from pilot import dr_service as svc
from pilot import dr_service_win as win

HOME = Path("C:/ProgramData/ShipPilot QA/中央演练")


class Controller:
    """Only Windows entry points are substituted. Native structs and callbacks remain real."""

    def __init__(self):
        self.calls = []
        self.handles = []
        self.identity = None
        self.values = {}
        self.state = win.STOPPED
        self.history = []
        self.kind = 0

    def OpenSCManagerW(self, machine, db, access):
        assert machine is db is None
        assert access in (1, 3)
        self.handles.append(101)
        return 101

    def CreateServiceW(
        self,
        manager,
        name,
        display,
        access,
        kind,
        mode,
        severity,
        cmd,
        group,
        tag,
        dependencies,
        account,
        password,
    ):
        assert manager == 101 and name == win.NAME and display == win.DISPLAY
        assert password is None and account == r"NT AUTHORITY\LocalService"
        assert group is tag is None and dependencies == "Tcpip\0\0"
        assert access == 0x10017 and mode == win.DISABLED
        if self.identity is not None:
            raise ct.WinError(1073)
        self.identity = win.Config(kind, mode, severity, cmd, None, 0, dependencies, account, display)
        self.calls.append("create")
        self.handles.append(102)
        return 102

    def OpenServiceW(self, manager, name, access):
        assert manager == 101 and name == win.NAME
        if self.identity is None:
            raise ct.WinError(1060)
        self.handles.append(102)
        return 102

    def CloseServiceHandle(self, handle):
        assert self.handles.pop() == handle

    def ChangeServiceConfig2W(self, handle, kind, value):
        assert handle == 102
        self.calls.append(("policy", kind))
        if kind == self.kind:
            raise ct.WinError(5)
        if kind == win.FAILURES:
            recovery = ct.cast(value, ct.POINTER(win.Recovery)).contents
            assert not recovery.command and not recovery.message
            steps = recovery.actions[: recovery.count]
            self.actions = (win.Action * len(steps))(*steps)
            self.values[kind] = win.Recovery(recovery.reset, None, None, len(steps), self.actions)
        else:
            self.values[kind] = win.DWORD(ct.cast(value, ct.POINTER(win.DWORD)).contents.value)

    def ChangeServiceConfigW(self, handle, kind, mode, severity, *rest):
        assert self.identity is not None
        assert kind == severity == 0xFFFFFFFF and rest == (None,) * 7
        assert handle == 102 and mode in (win.AUTO, win.DISABLED)
        self.identity.startup = mode
        self.calls.append(("startup", mode))

    def QueryServiceConfigW(self, handle, buf, size, needed):
        assert self.identity is not None
        ct.memmove(buf, ct.byref(self.identity), ct.sizeof(self.identity))

    def QueryServiceConfig2W(self, handle, kind, buf, size, needed):
        record = self.values[kind]
        assert size >= ct.sizeof(record)
        ct.memmove(buf, ct.byref(record), ct.sizeof(record))

    def QueryServiceStatusEx(self, handle, level, buf, size, needed):
        assert handle == 102 and level == 0
        current = ct.cast(buf, ct.POINTER(win.ProcessStatus)).contents
        current.state = self.state
        current.pid = 222 if self.state == win.RUNNING else 0

    def DeleteService(self, handle):
        self.identity = None
        self.calls.append("delete")

    def StartServiceW(self, handle, argc, argv):
        assert not argc and not argv
        self.calls.append("start")
        self.state = win.RUNNING

    def ControlService(self, handle, code, status):
        assert code == 1
        self.calls.append("stop")
        self.state = win.STOPPED

    def StartServiceCtrlDispatcherW(self, table):
        assert table[0].name == win.NAME and not table[1].name and not table[1].main
        table[0].main(0, None)

    def RegisterServiceCtrlHandlerExW(self, name, handler, context):
        assert name == win.NAME and context is None
        self.handler = handler
        return 103

    def SetServiceStatus(self, handle, status):
        assert handle == 103
        row = ct.cast(status, ct.POINTER(win.Status)).contents
        self.history.append((row.state, row.accept, row.progress, row.wait, row.exit, row.detail))


@pytest.fixture
def scm(monkeypatch):
    control = Controller()
    monkeypatch.setattr(win, "api", control)
    monkeypatch.setattr(svc, "check_home", lambda home: None)
    yield control
    assert not control.handles


def manage(action):
    return svc.manage(action, HOME)


def test_service_install_lifecycle(scm):
    assert manage("status") == {"installed": False}
    result = manage("install")
    assert result["startup"] == "automatic" and result["state"] == "stopped"
    assert result["recovery_ok"] and result["service_sid"]
    assert result["restart_delays_ms"] == [5000, 30000, 120000]
    assert result["reset_seconds"] == 86400
    assert scm.actions[3].kind == 0 and len(scm.actions) == 4
    assert manage("start")["pid"] == 222
    assert manage("start")["state"] == "running"
    assert scm.calls.count("start") == 1
    assert manage("stop")["state"] == "stopped"
    assert manage("stop")["startup"] == "automatic"
    assert scm.calls.count("stop") == 1
    assert manage("start")["state"] == "running"
    assert manage("disable")["startup"] == "disabled"
    assert scm.calls[-2:] == [("startup", win.DISABLED), "stop"]
    with pytest.raises(svc.Rejected, match="DISABLED"):
        manage("start")
    assert manage("enable")["state"] == "stopped"
    assert manage("start")["state"] == "running"
    assert manage("disable")["state"] == "stopped"
    assert manage("uninstall")["delete_requested"]
    assert not manage("status")["installed"]


def test_service_install_never_replaces(scm):
    manage("install")
    with pytest.raises(OSError) as error:
        manage("install")
    assert error.value.winerror == 1073
    assert "delete" not in scm.calls and manage("status")["installed"]


@pytest.mark.parametrize("failure", [win.SID_TYPE, win.FAILURES, win.NONCRASH])
def test_service_partial_install_rollback(scm, failure):
    scm.kind = failure
    with pytest.raises(OSError):
        manage("install")
    assert scm.calls[-1] == "delete" and ("startup", win.AUTO) not in scm.calls
    assert not manage("status")["installed"]


def test_service_preflight_before_create(scm, monkeypatch):
    def invalid(home):
        raise ValueError("unconfigured")

    monkeypatch.setattr(svc, "check_home", invalid)
    with pytest.raises(ValueError):
        manage("install")
    assert not scm.calls


@pytest.mark.parametrize("action", ["start", "stop", "disable", "enable", "uninstall"])
def test_service_missing_is_not_success(scm, action):
    with pytest.raises(svc.Rejected, match="MISSING"):
        manage(action)


@pytest.mark.parametrize(
    "field,wrong", [("account", "LocalSystem"), ("command", "other.exe"), ("kind", 32)]
)
def test_service_identity_mismatch(scm, field, wrong):
    manage("install")
    setattr(scm.identity, field, wrong)
    before = scm.calls[:]
    for action in ("start", "stop", "disable", "enable", "uninstall", "status"):
        with pytest.raises(svc.Rejected, match="MISMATCH"):
            manage(action)
    assert scm.calls == before


@pytest.mark.parametrize("field", ["sid", "noncrash", "reset", "actions", "terminal"])
def test_service_drift_blocks_restart_but_allows_isolation(scm, field):
    manage("install")
    if field == "sid":
        scm.values[win.SID_TYPE].value = 0
    elif field == "noncrash":
        scm.values[win.NONCRASH].value = 0
    elif field == "reset":
        scm.values[win.FAILURES].reset = 1
    elif field == "actions":
        scm.actions[0].delay = 0
    else:
        scm.actions[3].kind = 1
    assert not manage("status")["recovery_ok"]
    with pytest.raises(svc.Rejected, match="RECOVERY"):
        manage("start")
    assert manage("disable")["startup"] == "disabled"


@pytest.mark.parametrize("active", [True, False])
def test_service_uninstall_safeguards(scm, active):
    manage("install")
    if active:
        manage("start")
        scm.identity.startup = win.DISABLED
    with pytest.raises(svc.Rejected, match="ACTIVE"):
        manage("uninstall")
    assert "delete" not in scm.calls


@pytest.mark.parametrize("action", ["start", "stop"])
def test_service_stuck_pending(scm, monkeypatch, action):
    manage("install")
    scm.state = win.STARTING
    monkeypatch.setattr(svc, "WAIT", 0)
    with pytest.raises(svc.Rejected, match="TIMEOUT"):
        manage(action)


@pytest.mark.parametrize(
    "name",
    [
        "relative",
        "C:/Another/../folder",
        "//server/share/hub",
        "C:/%TEMP%/hub",
        'C:/data/"hub',
        "C:/bad /hub",
        "C:/bad./hub",
        "C:/data:fork",
        "C:/data/NUL",
        "C:/data\nbad",
    ],
)
def test_service_rejects_unsafe_command_path(scm, name):
    with pytest.raises(svc.Rejected, match="PATH"):
        svc.manage("install", Path(name))
    assert not scm.calls


def test_service_home_outside_code(scm):
    with pytest.raises(svc.Rejected, match="SEPARATE_HOME"):
        svc.manage("install", svc.ROOT / "Hub")


def test_service_plan_no_side_effect(scm):
    plan = manage("plan")
    assert plan["dry_run"] and not scm.calls
    assert plan["grant_to"] == r"NT SERVICE\ShipPilotWH1"
    assert plan["command"].startswith(
        '"' + getattr(sys, "_base_executable", sys.executable) + '" -I -S -B -X utf8 "'
    )
    assert plan["command"].endswith('" _host --home "' + str(HOME) + '"')


def test_service_base_process_bootstrap(tmp_path):
    # Use the exact planned image in dry-run mode, with an unrelated working directory.
    image = svc.image(HOME).replace('" _host --home "', '" plan --home "')
    child = subprocess.run(image, cwd=tmp_path, text=True, capture_output=True, timeout=25, check=True)
    assert json.loads(child.stdout)["command"] == svc.image(HOME)


def test_service_native_read_only():
    # A missing registration, an installed service, or Windows denying this
    # user query access are all legitimate. Never install in automated tests.
    try:
        with win.connect("status", "") as service:
            if service:
                assert service.status()["state"] in range(1, 8)
                assert service.config()["command"]
    except OSError as exc:
        assert exc.winerror == 5


@pytest.mark.parametrize("signal", [1, 5])
def test_service_native_callbacks_and_shutdown(scm, monkeypatch, signal):
    def runtime(home, stop, ready):
        assert home == HOME and not stop.is_set()
        assert scm.handler(1, 0, None, None) == 1061
        ready()
        assert scm.handler(4, 0, None, None) == 0
        assert scm.handler(2, 0, None, None) == 120
        thread = threading.Thread(target=scm.handler, args=(signal, 0, None, None))
        thread.start()
        thread.join(5)
        assert stop.is_set()
        assert scm.handler(signal, 0, None, None) == 0

    monkeypatch.setitem(sys.modules, "pilot.dr_runtime", SimpleNamespace(run=runtime))
    lifecycle = svc.Lifecycle(HOME)
    assert win.dispatch(lifecycle) == 0
    assert lifecycle.control(1) == 1061
    assert scm.history == [
        (2, 0, 1, 90000, 0, 0),
        (2, 0, 2, 90000, 0, 0),
        (4, 5, 0, 0, 0, 0),
        (3, 0, 1, 90000, 0, 0),
        (1, 0, 0, 0, 0, 0),
    ]


@pytest.mark.parametrize("failure,detail", [("init", 1), ("runtime", 2), ("return", 3), ("shutdown", 2)])
def test_service_abnormal_exit_requests_recovery(scm, monkeypatch, failure, detail):
    def runtime(home, stop, ready):
        if failure != "init":
            ready()
        if failure == "return":
            return
        if failure == "shutdown":
            scm.handler(1, 0, None, None)
        raise RuntimeError("simulated runtime failure")

    monkeypatch.setitem(sys.modules, "pilot.dr_runtime", SimpleNamespace(run=runtime))
    assert win.dispatch(svc.Lifecycle(HOME)) == detail
    assert scm.history[-1] == (1, 0, 0, 0, 1066, detail)
    assert sum(row[0] == win.STOPPED for row in scm.history) == 1


def test_service_errors_are_redacted(scm, monkeypatch, capsys):
    def denied(home):
        raise RuntimeError("test credential should not be printed")

    monkeypatch.setattr(svc, "check_home", denied)
    monkeypatch.setattr(sys, "argv", ["service", "install", "--home", str(HOME)])
    assert svc.main() == 2
    assert json.loads(capsys.readouterr().err) == dict(error="DR_SERVICE_FAILED", winerror=None)


def _managed_round(home, fail):
    """Run in a disposable interpreter, with real TLS, storage and service callbacks."""
    from unittest.mock import patch

    from pilot import dr_runtime, net_hub, net_wire

    process = Controller()
    inject = threading.Event()
    pulse = dr_runtime.Watch.pulse

    def check(self, failures):
        pulse(self, failures)
        if inject.is_set():
            raise RuntimeError("simulated loss of runtime monitor")

    lifecycle = svc.Lifecycle(home)
    result = []
    with patch.object(win, "api", process), patch.object(dr_runtime.Watch, "pulse", check):
        runner = threading.Thread(target=lambda: result.append(win.dispatch(lifecycle)), daemon=True)
        runner.start()
        deadline = time.monotonic() + 60
        while not (lifecycle.state == win.RUNNING and (dr_runtime.health(home) or {}).get("ready")):
            assert time.monotonic() < deadline and runner.is_alive(), (result, process.history)
            time.sleep(0.2)
        node = home.parent / "node"
        if fail:
            bundle = home.parent / "bundle.json"
            net_hub.issue(home, "ST-03", bundle)
            net_wire.enroll(node, bundle)
        seq = 1 if fail else 2
        assert net_wire.exchange(node, dict(seq=seq, health="OK", pending=0, event=None))["seq"] == seq
        if fail:
            inject.set()
        else:
            assert process.handler(1, 0, None, None) == 0
        runner.join(40)
        assert result == ([2] if fail else [0])
        assert process.history[-1][0] == win.STOPPED
        assert process.history[-1][-2:] == ((1066, 2) if fail else (0, 0))
    return process.history[-1][-2:]


def test_service_isolated_process_recovery(scm, tmp_path):
    import sysconfig

    from pilot import dr_archive, dr_runtime
    from tests.hub_process import local

    home = tmp_path / "managed"
    local(home)
    dr_archive.configure(home, tmp_path / "vault", tmp_path / "backup.key")
    manage("install")
    # The first process deliberately loses its monitoring thread. Emulate only
    # the SCM decision to relaunch, using the actual configured first delay.
    script = """
import json, runpy, sys
host, home, fail, packages = sys.argv[1:]
sys.argv = [host, "plan", "--home", "C:/ProgramData/ShipPilot QA/central"]
try:
    runpy.run_path(host, run_name="__main__")
except SystemExit as exc:
    assert exc.code == 0
if packages:
    sys.path.append(packages)
from pathlib import Path
from tests.dr_service import _managed_round
print(json.dumps(_managed_round(Path(home), fail=="1")))
"""
    # CI can use a global Python; the staged Windows install must use its own .venv.
    packages = "" if svc.SITE.is_dir() else sysconfig.get_path("purelib")
    for fail in (1, 0):
        child = subprocess.run(
            [
                getattr(sys, "_base_executable", sys.executable),
                "-I",
                "-S",
                "-B",
                "-X",
                "utf8",
                "-c",
                script,
                str(svc.ROOT / "pilot/dr_service.py"),
                str(home),
                str(fail),
                packages,
            ],
            capture_output=True,
            text=True,
            encoding="utf8",
            timeout=120,
            cwd=tmp_path,
        )
        assert child.returncode == 0, child.stderr
        result = json.loads(child.stdout.splitlines()[-1])
        if fail:
            assert result == [1066, 2] and scm.values[win.NONCRASH].value and scm.actions[0].kind == 1
            assert dr_runtime.health(home)["state"] == "FAILED"
            time.sleep(scm.actions[0].delay / 1000)
        else:
            assert result == [0, 0]
            assert dr_runtime.health(home)["state"] == "STOPPED"
            assert dr_archive.status(home)["last_success"] > 0

"""Install and supervise one local WH1 hub using the Windows Service Control Manager."""

import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).absolute().parents[1]
SITE = ROOT / "runtime/Lib/site-packages"
if not SITE.is_dir():
    SITE = ROOT / ".venv/Lib/site-packages"
if __name__ == "__main__" and not __package__:
    # Service startup runs the base interpreter directly in isolated mode.
    # Never load the caller's working directory, profile, or .pth scripts.
    sys.path.extend([str(ROOT), str(SITE)])

from pilot import dr_service_win as win  # noqa: E402 - isolated SCM bootstrap above

STATES = {
    win.STOPPED: "stopped",
    win.STARTING: "starting",
    win.STOPPING: "stopping",
    win.RUNNING: "running",
}
WAIT = 90


class Rejected(RuntimeError):
    pass


def ensure(test, code):
    if not test:
        raise Rejected("DR_SERVICE_" + code)


def _local(path):
    ensure(
        path.is_absolute()
        and path.parent != path
        and not path.drive.startswith("\\")
        and str(path).isprintable()
        and not any(c in str(path) for c in '"%<>|?*')
        and all(":" not in part and not part.endswith((" ", ".")) for part in path.parts[1:])
        and not any(p.is_reserved() or p.is_symlink() or p.is_junction() for p in (*path.parents, path))
        and not path.resolve().drive.startswith("\\"),
        "PATH",
    )
    return path


def image(home):
    _local(home)
    base = _local(Path(getattr(sys, "_base_executable", sys.executable)))
    host = _local(ROOT / "pilot/dr_service.py")
    ensure(not home.is_relative_to(ROOT) and not ROOT.is_relative_to(home), "SEPARATE_HOME")
    ensure(not home.is_relative_to(base.parent) and not base.is_relative_to(home), "SEPARATE_HOME")
    ensure(base.is_file() and host.is_file(), "HOST")
    # SCM must launch the dispatcher, not a shell or a venv redirector process.
    return f'"{base}" -I -S -B -X utf8 "{host}" _host --home "{home}"'


def check_home(home):
    ensure(_local(SITE).is_dir(), "ENVIRONMENT")
    from core.common import Problem
    from pilot.dr_runtime import preflight

    try:
        preflight(home)
    except Problem as exc:
        # Only centrally defined codes may cross the command boundary.
        raise Rejected(exc.code) from exc


def _policy(config):
    return (
        config["actions"] == win.ACTIONS
        and config["reset"] == win.RESET_SECONDS
        and config["noncrash"]
        and config["service_sid"]
    )


def _read(service, command):
    cfg = service.config()
    ensure(
        cfg["command"] == command
        and cfg["kind"] == win.OWN_PROCESS
        and cfg["account"].casefold() == win.ACCOUNT.casefold(),
        "MISMATCH",
    )
    return cfg


def _wait(service, target):
    deadline = time.monotonic() + WAIT
    while True:
        row = service.status()
        if row["state"] == target:
            return
        ensure(row["state"] in (win.STARTING, win.STOPPING), "TRANSITION")
        ensure(time.monotonic() < deadline, "TIMEOUT")
        time.sleep(0.25)


def _stop(service):
    deadline = time.monotonic() + WAIT
    while True:
        state = service.status()["state"]
        if state == win.STOPPED:
            return
        if state == win.RUNNING:
            service.stop()
            _wait(service, win.STOPPED)
            return
        ensure(state in (win.STARTING, win.STOPPING), "TRANSITION")
        ensure(time.monotonic() < deadline, "TIMEOUT")
        time.sleep(0.25)


def _describe(service, cfg):
    row = service.status()
    return dict(
        installed=True,
        state=STATES.get(row["state"], "unknown"),
        pid=row["pid"],
        win32_exit=row["win32_exit"],
        detail=row["detail"],
        startup={win.AUTO: "automatic", win.DISABLED: "disabled"}.get(cfg["startup"], "other"),
        recovery_ok=_policy(cfg),
        account=cfg["account"],
        service_sid=cfg["service_sid"],
        reset_seconds=cfg["reset"],
        restart_delays_ms=[delay for kind, delay in cfg["actions"] if kind == 1],
    )


def manage(action, home):
    cmd = image(home)
    if action == "plan":
        return dict(
            dry_run=True,
            command=cmd,
            account=win.ACCOUNT,
            grant_to="NT SERVICE\\" + win.NAME,
            startup="automatic",
            reset_seconds=win.RESET_SECONDS,
            environment_present=SITE.is_dir(),
            restart_delays_ms=[delay for kind, delay in win.ACTIONS if kind == 1],
        )
    if action == "install":
        check_home(home)
    with win.connect(action, cmd) as service:
        if service is None:
            ensure(action == "status", "MISSING")
            return dict(installed=False)
        if action == "install":
            try:
                service.configure()
                ensure(_policy(_read(service, cmd)), "RECOVERY")
                service.startup(win.AUTO)
                cfg = _read(service, cmd)
                ensure(cfg["startup"] == win.AUTO and _policy(cfg), "CONFIG")
                return _describe(service, cfg)
            except BaseException:
                # Only the handle freshly returned by CreateServiceW is eligible.
                service.delete()
                raise

        cfg = _read(service, cmd)
        if action == "status":
            return _describe(service, cfg)
        if action in ("start", "enable"):
            ensure(_policy(cfg), "RECOVERY")
            check_home(home)
            if action == "enable":
                service.startup(win.AUTO)
                cfg = _read(service, cmd)
            ensure(cfg["startup"] == win.AUTO, "DISABLED")
            if action == "start":
                state = service.status()["state"]
                if state == win.STOPPED:
                    service.start()
                _wait(service, win.RUNNING)
        elif action in ("stop", "disable"):
            if action == "disable":
                # Stop alone cannot suppress a restart previously queued by SCM.
                service.startup(win.DISABLED)
                cfg = _read(service, cmd)
                ensure(cfg["startup"] == win.DISABLED, "CONFIG")
            _stop(service)
        elif action == "uninstall":
            ensure(cfg["startup"] == win.DISABLED and service.status()["state"] == win.STOPPED, "ACTIVE")
            service.delete()
            return dict(delete_requested=True)
        return _describe(service, cfg)


class Lifecycle:
    """Translate a blocking runtime into the ordered status transitions required by SCM."""

    def __init__(self, home):
        self.home = home
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.state = 0
        self.report = None

    def _send(self, state, progress=0, detail=0):
        flags = 1 | 4 if state == win.RUNNING else 0  # STOP | SHUTDOWN
        status = win.Status(
            win.OWN_PROCESS,
            state,
            flags,
            1066 if detail else 0,
            detail,
            progress,
            WAIT * 1000 if progress else 0,
        )
        self.state = state
        if self.report is None:
            raise Rejected("DR_SERVICE_UNREGISTERED")
        self.report(status)

    def control(self, code):
        if code == 4:  # INTERROGATE
            return 0
        if code not in (1, 5):  # STOP, SHUTDOWN
            return 120
        with self.lock:
            if self.state == win.STOPPING:
                return 0
            if self.state != win.RUNNING:
                return 1061
            try:
                self._send(win.STOPPING, 1)
            finally:
                self.stop.set()
        return 0

    def ready(self):
        with self.lock:
            ensure(self.state == win.STARTING, "ORDER")
            self._send(win.RUNNING)

    def run(self, report):
        self.report = report
        with self.lock:
            self._send(win.STARTING, 1)
        try:
            # Report START_PENDING before importing the application and opening storage.
            from pilot.dr_runtime import run

            with self.lock:
                self._send(win.STARTING, 2)
            run(self.home, self.stop, self.ready)
            detail = 0 if self.state == win.STOPPING else 3
        except BaseException:
            detail = 1 if self.state == win.STARTING else 2
        with self.lock:
            # Exactly one STOPPED closes the registration, after runtime cleanup.
            self._send(win.STOPPED, detail=detail)
        return detail


def main():
    parser = argparse.ArgumentParser(description="WH1 Windows 中央服务管理")
    parser.add_argument("action", choices=(*win.ACCESS, "plan", "_host"))
    parser.add_argument("--home", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.action == "_host":
            os.chdir(ROOT)
            if sys.stdout is None:
                sys.stdout = open(os.devnull, "w", encoding="utf8")
            if sys.stderr is None:
                sys.stderr = open(os.devnull, "w", encoding="utf8")
            return win.dispatch(Lifecycle(args.home))
        result = manage(args.action, args.home)
        print(json.dumps(dict(service=win.NAME, simulated=True, production_open=False, **result)))
        return 0
    except Exception as exc:
        code = str(exc) if isinstance(exc, Rejected) else "DR_SERVICE_FAILED"
        print(json.dumps(dict(error=code, winerror=getattr(exc, "winerror", None))), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

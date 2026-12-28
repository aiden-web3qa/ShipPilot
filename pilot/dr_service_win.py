"""Typed Windows SCM calls for just the local WH1 own-process service."""

import ctypes as ct
from contextlib import contextmanager
from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR, LPVOID, LPWSTR

NAME = "ShipPilotWH1"
DISPLAY = "ShipPilot WH1 Central Hub"
ACCOUNT = r"NT AUTHORITY\LocalService"
OWN_PROCESS, AUTO, DISABLED = 16, 2, 4
QUERY_CONFIG, CHANGE_CONFIG, QUERY_STATUS, START, STOP, DELETE = 1, 2, 4, 16, 32, 65536
STOPPED, STARTING, STOPPING, RUNNING = 1, 2, 3, 4
FAILURES, NONCRASH, SID_TYPE = 2, 4, 5
RESET_SECONDS = 86400
# SCM repeats the last action. A terminal SC_ACTION_NONE bounds restart storms.
ACTIONS = ((1, 5000), (1, 30000), (1, 120000), (0, 0))
ACCESS = {
    "install": CHANGE_CONFIG | START | DELETE,
    "start": START,
    "stop": STOP,
    "disable": CHANGE_CONFIG | STOP,
    "enable": CHANGE_CONFIG,
    "status": 0,
    "uninstall": DELETE,
}


class Status(ct.Structure):
    _fields_ = [(name, DWORD) for name in ("kind", "state", "accept", "exit", "detail", "progress", "wait")]


class ProcessStatus(Status):
    _fields_ = [("pid", DWORD), ("flags", DWORD)]


class Config(ct.Structure):
    _fields_ = [
        ("kind", DWORD),
        ("startup", DWORD),
        ("severity", DWORD),
        ("command", LPWSTR),
        ("group", LPWSTR),
        ("tag", DWORD),
        ("dependencies", LPWSTR),
        ("account", LPWSTR),
        ("display", LPWSTR),
    ]


class Action(ct.Structure):
    _fields_ = [("kind", DWORD), ("delay", DWORD)]


class Recovery(ct.Structure):
    _fields_ = [
        ("reset", DWORD),
        ("message", LPWSTR),
        ("command", LPWSTR),
        ("count", DWORD),
        ("actions", ct.POINTER(Action)),
    ]


Main = ct.WINFUNCTYPE(None, DWORD, ct.POINTER(LPWSTR))
Handler = ct.WINFUNCTYPE(DWORD, DWORD, DWORD, LPVOID, LPVOID)


class Entry(ct.Structure):
    _fields_ = [("name", LPWSTR), ("main", Main)]


def _check(result, function, args):
    if not result:
        raise ct.WinError(ct.get_last_error())
    return result


def _bind():
    lib = ct.WinDLL("advapi32.dll", use_last_error=True)

    def define(name, result, *args):
        call = getattr(lib, name)
        call.restype, call.argtypes, call.errcheck = result, args, _check

    define("OpenSCManagerW", HANDLE, LPCWSTR, LPCWSTR, DWORD)
    define("OpenServiceW", HANDLE, HANDLE, LPCWSTR, DWORD)
    define("CloseServiceHandle", BOOL, HANDLE)
    define(
        "CreateServiceW",
        HANDLE,
        HANDLE,
        LPCWSTR,
        LPCWSTR,
        DWORD,
        DWORD,
        DWORD,
        DWORD,
        LPCWSTR,
        LPCWSTR,
        LPVOID,
        LPCWSTR,
        LPCWSTR,
        LPCWSTR,
    )
    define(
        "ChangeServiceConfigW",
        BOOL,
        HANDLE,
        DWORD,
        DWORD,
        DWORD,
        LPCWSTR,
        LPCWSTR,
        LPVOID,
        LPCWSTR,
        LPCWSTR,
        LPCWSTR,
        LPCWSTR,
    )
    define("ChangeServiceConfig2W", BOOL, HANDLE, DWORD, LPVOID)
    define("QueryServiceConfigW", BOOL, HANDLE, LPVOID, DWORD, ct.POINTER(DWORD))
    define("QueryServiceConfig2W", BOOL, HANDLE, DWORD, LPVOID, DWORD, ct.POINTER(DWORD))
    define("QueryServiceStatusEx", BOOL, HANDLE, DWORD, LPVOID, DWORD, ct.POINTER(DWORD))
    define("StartServiceW", BOOL, HANDLE, DWORD, LPVOID)
    define("ControlService", BOOL, HANDLE, DWORD, ct.POINTER(Status))
    define("DeleteService", BOOL, HANDLE)
    define("StartServiceCtrlDispatcherW", BOOL, ct.POINTER(Entry))
    define("RegisterServiceCtrlHandlerExW", HANDLE, LPCWSTR, Handler, LPVOID)
    define("SetServiceStatus", BOOL, HANDLE, ct.POINTER(Status))
    return lib


api = _bind()


class Service:
    def __init__(self, handle):
        self.handle = handle

    def config(self):
        # QueryServiceConfig[2] documents an 8 KiB maximum. Keep buffers alive
        # while copying their embedded string and SC_ACTION pointers.
        buf = ct.create_string_buffer(8192)
        extra = ct.create_string_buffer(8192)
        needed, noncrash, sid = DWORD(), BOOL(), DWORD()
        api.QueryServiceConfigW(self.handle, buf, ct.sizeof(buf), ct.byref(needed))
        cfg = Config.from_buffer(buf)
        api.QueryServiceConfig2W(self.handle, FAILURES, extra, ct.sizeof(extra), ct.byref(needed))
        recovery = Recovery.from_buffer(extra)
        api.QueryServiceConfig2W(
            self.handle, NONCRASH, ct.byref(noncrash), ct.sizeof(noncrash), ct.byref(needed)
        )
        api.QueryServiceConfig2W(self.handle, SID_TYPE, ct.byref(sid), ct.sizeof(sid), ct.byref(needed))
        actions = (
            tuple((a.kind, a.delay) for a in recovery.actions[: recovery.count]) if recovery.count else ()
        )
        return dict(
            command=cfg.command,
            kind=cfg.kind,
            startup=cfg.startup,
            account=cfg.account or "",
            actions=actions,
            reset=recovery.reset,
            noncrash=bool(noncrash.value),
            service_sid=sid.value == 1,
        )

    def configure(self):
        steps = (Action * len(ACTIONS))(*(Action(*pair) for pair in ACTIONS))
        values = Recovery(RESET_SECONDS, None, None, len(ACTIONS), steps)
        api.ChangeServiceConfig2W(self.handle, SID_TYPE, ct.byref(DWORD(1)))
        api.ChangeServiceConfig2W(self.handle, FAILURES, ct.byref(values))
        api.ChangeServiceConfig2W(self.handle, NONCRASH, ct.byref(BOOL(1)))

    def startup(self, mode):
        keep = 0xFFFFFFFF
        api.ChangeServiceConfigW(self.handle, keep, mode, keep, None, None, None, None, None, None, None)

    def status(self):
        value, size = ProcessStatus(), DWORD()
        api.QueryServiceStatusEx(self.handle, 0, ct.byref(value), ct.sizeof(value), ct.byref(size))
        return dict(state=value.state, pid=value.pid, win32_exit=value.exit, detail=value.detail)

    def start(self):
        api.StartServiceW(self.handle, 0, None)

    def stop(self):
        api.ControlService(self.handle, 1, ct.byref(Status()))

    def delete(self):
        api.DeleteService(self.handle)


@contextmanager
def connect(action, command):
    access = ACCESS[action] | QUERY_CONFIG | QUERY_STATUS
    manager = api.OpenSCManagerW(None, None, 3 if action == "install" else 1)
    try:
        if action == "install":
            # This never takes over an existing service. Until configured the
            # new registration cannot be started, even by another administrator.
            handle = api.CreateServiceW(
                manager,
                NAME,
                DISPLAY,
                access,
                OWN_PROCESS,
                DISABLED,
                1,
                command,
                None,
                None,
                "Tcpip\0\0",
                ACCOUNT,
                None,
            )
        else:
            try:
                handle = api.OpenServiceW(manager, NAME, access)
            except OSError as exc:
                if exc.winerror != 1060:
                    raise
                yield None
                return
        try:
            yield Service(handle)
        finally:
            api.CloseServiceHandle(handle)
    finally:
        api.CloseServiceHandle(manager)


def dispatch(lifecycle):
    """Keep the entire callback table alive until SCM disconnects the process."""
    result = 1

    @Handler
    def handler(code, event, data, context):
        try:
            return lifecycle.control(code)
        except BaseException:
            return 1064  # ERROR_EXCEPTION_IN_SERVICE

    @Main
    def service_main(argc, argv):
        nonlocal result
        try:
            registration = api.RegisterServiceCtrlHandlerExW(NAME, handler, None)

            def report(status):
                api.SetServiceStatus(registration, ct.byref(status))

            result = lifecycle.run(report)
        except BaseException:
            # Never let an exception escape a ctypes callback. Failure without
            # STOPPED is treated as a crash by the SCM.
            result = 1

    table = (Entry * 2)(Entry(NAME, service_main), Entry())
    api.StartServiceCtrlDispatcherW(table)
    return result

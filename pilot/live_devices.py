"""Between-job USB monitor. Capture owns the devices and rechecks them independently."""

import threading
import time
from copy import deepcopy

from pilot import field_camera, field_serial

SCENARIOS = (
    "NORMAL",
    "DISCONNECT",
    "PORT_SWAP",
    "WRONG_DEVICE",
    "DUPLICATE",
    "CAMERA_DISCONNECT",
    "CAMERA_SWAP",
)
VERIFY_MS = 250
HEARTBEAT_MS = 1000
STALE_MS = 15000
FIRST_RETRY_MS = 500
MAX_RETRY_MS = 8000
PROBE_MAX_MS = 30000

# The inventory is kept private. Snapshots contain only fixed codes and counts.
_REASONS = frozenset(
    {
        "SERIAL_IO",
        "SERIAL_TIMEOUT",
        "SERIAL_CHECK",
        "SERIAL_DRIVER",
        "WRONG_DEVICE",
        "SCAN_DISCONNECT",
        "SCALE_DISCONNECT",
        "CAMERA_DISCONNECT",
        "CAMERA_CHECK",
        "CAMERA_IO",
        "CAMERA_TIMEOUT",
        "CAMERA_INVENTORY",
        "DEVICE_FAULT",
        "DEVICE_IO",
        "DEVICE_TIMEOUT",
        "DEVICE_MISSING",
        "DEVICE_CONFLICT",
        "DISCONNECT",
        "CAPTURE_FAILED",
        "STATION_IO",
    }
)
_FAKE = {
    "scanner": dict(vid=1, pid=1, serial="sim-scanner"),
    "scale": dict(vid=1, pid=2, serial="sim-scale"),
}
_VIEWS = {"top": "sim-top", "side": "sim-side"}


class _Loss(Exception):
    """A fixed failure code, without paths, serial numbers or provider messages."""


def _usb_ports(expected, items):
    if not isinstance(items, (tuple, list)) or not items or len(items) > 1024:
        raise _Loss("DEVICE_MISSING")
    binding = []
    for role in field_serial.ROLES:
        matches = [
            p.get("port")
            for p in items
            if isinstance(p, dict)
            and all(type(p.get(k)) is type(v) and p[k] == v for k, v in expected[role].items())
        ]
        if not matches:
            raise _Loss("WRONG_DEVICE")
        if len(matches) != 1:
            raise _Loss("DEVICE_CONFLICT")
        port = matches[0]
        if not isinstance(port, str) or not field_serial.COM.fullmatch(port):
            raise _Loss("WRONG_DEVICE")
        if sum(1 for row in items if isinstance(row, dict) and row.get("port") == port) != 1:
            raise _Loss("DEVICE_CONFLICT")
        binding.append(port)
    return tuple(binding)


def _check_views(expected, items):
    # Inventory order is irrelevant. A role map, when supplied by a bench,
    # additionally checks assignments. Physical placement needs visual review.
    if isinstance(items, dict):
        if any(items.get(role) != expected[role] for role in _VIEWS):
            raise _Loss("WRONG_DEVICE")
        items = list(items.values())
    if not isinstance(items, (tuple, list)) or len(items) > 1024:
        raise _Loss("CAMERA_DISCONNECT")
    names = [name.lower() for name in items if isinstance(name, str) and name.isascii()]
    for role in _VIEWS:
        hits = names.count(expected[role].lower())
        if not hits:
            raise _Loss("CAMERA_DISCONNECT")
        if hits > 1:
            raise _Loss("DEVICE_CONFLICT")


def _fake_serial(scenario):
    ports = ("COM3", "COM4") if scenario != "PORT_SWAP" else ("COM4", "COM3")
    rows = [dict(port=port, **_FAKE[role]) for port, role in zip(ports, field_serial.ROLES, strict=True)]
    if scenario == "DISCONNECT":
        rows.pop(0)
    elif scenario == "WRONG_DEVICE":
        rows[1]["serial"] = "wrong"
    elif scenario == "DUPLICATE":
        rows.append(dict(rows[1], port="COM5"))
    return rows


def _fake_views(scenario):
    if scenario == "CAMERA_DISCONNECT":
        return []
    if scenario == "CAMERA_SWAP":
        return dict(top=_VIEWS["side"], side=_VIEWS["top"])
    return _VIEWS


class Devices:
    """Poll on the owning service's schedule, never overlap two inventories.

    The injected clock returns monotonic seconds. A test probe returns the
    (serial rows, camera names) tuple normally produced by local discovery.
    A successful probe confirms identity, not frame quality or port availability.
    """

    def __init__(self, serial=None, cameras=None, *, clock=time.monotonic, probe=None):
        if serial is not None:
            field_serial.validate_config(serial)
        if cameras is not None:
            cameras = field_camera.validate_config(cameras)
        self._serial = deepcopy(serial)
        self._cameras = deepcopy(cameras)
        self._clock = clock
        self._probe = probe
        self._lock = threading.Lock()
        self._scenario = "NORMAL"
        self._state = "STARTING"
        self._epoch = 0
        self._probing = False
        self._paused = False
        self._failures = 0
        self._rebinds = 0
        self._issues: list[str] = []
        self._binding: tuple | None = None
        self._candidate: tuple | None = None
        self._checked = 0
        self._due = self._ms()

    def _ms(self):
        return round(self._clock() * 1000)

    def _identity(self, scenario):
        if self._probe is None:
            rows = field_serial.list_devices() if self._serial is not None else _fake_serial(scenario)
            names = field_camera.list_devices() if self._cameras is not None else _fake_views(scenario)
        else:
            rows, names = self._probe()
        binding = _usb_ports(self._serial or _FAKE, rows)
        _check_views(self._cameras or _VIEWS, names)
        return binding

    def _invalidate(self, state, now, issues):
        self._epoch += 1
        self._state = state
        self._candidate = None
        self._issues = issues
        self._due = now

    def _loss(self, reason, now):
        self._invalidate("OFFLINE", now, [reason])
        self._failures += 1
        self._due += min(MAX_RETRY_MS, FIRST_RETRY_MS << min(self._failures - 1, 4))

    def _expire(self, now):
        if self._state in ("READY", "VERIFYING") and not 0 <= now - self._checked < STALE_MS:
            self._invalidate("STARTING", now, ["REFRESH_REQUIRED"])

    def _confirm(self, binding, now):
        self._checked = now
        if self._state == "READY" and self._binding == binding:
            self._due = now + HEARTBEAT_MS
            return
        if self._candidate != binding:
            if self._state in ("READY", "VERIFYING"):
                self._epoch += 1
            self._candidate = binding
            self._state = "VERIFYING"
            self._due = now + VERIFY_MS
            return
        if self._binding is not None and self._binding != binding:
            self._rebinds += 1
        self._binding = binding
        self._candidate = None
        self._failures = 0
        self._issues = []
        self._state = "READY"
        self._due = now + HEARTBEAT_MS

    def _status(self, now):
        return dict(
            state="PAUSED" if self._paused and self._state == "READY" else self._state,
            ready=self._state == "READY" and not self._probing and not self._paused,
            epoch=self._epoch,
            probing=self._probing,
            paused=self._paused,
            retry_ms=max(0, self._due - now) if self._state != "STOPPED" else 0,
            failures=self._failures,
            rebinds=self._rebinds,
            issues=self._issues.copy(),
            serial_simulated=self._serial is None,
            camera_simulated=self._cameras is None,
            scenario=self._scenario,
        )

    def snapshot(self):
        with self._lock:
            now = self._ms()
            if not self._probing and not self._paused:
                self._expire(now)
            return self._status(now)

    def pause(self):
        """Reserve a confirmed inventory for one capture, excluding all probes."""
        with self._lock:
            now = self._ms()
            if not self._paused and not self._probing:
                self._expire(now)
                if self._state == "READY":
                    self._paused = True
            return self._status(now)

    def resume(self):
        """Refresh after capture. A moved port or loss invalidates the old epoch."""
        return self._poll(True, True)

    def poll(self, force=False):
        return self._poll(force, False)

    def _poll(self, force, resume):
        with self._lock:
            start = self._ms()
            if self._state == "STOPPED" or self._probing or self._paused != resume:
                return self._status(start)
            if resume:
                self._paused = False
            else:
                self._expire(start)
            if start < self._due and not (force and self._state == "READY"):
                return self._status(start)
            ticket = self._epoch
            scenario = self._scenario
            self._probing = True
        # Discovery has its own process timeouts. Never hold the state lock
        # while waiting for an OS probe or an external inventory provider.
        reason = None
        binding = None
        try:
            binding = self._identity(scenario)
        except _Loss as exc:
            reason = str(exc)
        except Exception:
            reason = "DEVICE_IO"
        finally:
            with self._lock:
                self._probing = False
                now = self._ms()
                if ticket == self._epoch:
                    if not 0 <= now - start <= PROBE_MAX_MS:
                        self._loss("DEVICE_TIMEOUT", now)
                    elif reason or binding is None:
                        self._loss(reason or "DEVICE_IO", now)
                    else:
                        self._confirm(binding, now)
                status = self._status(now)
        return status

    def fault(self, reason: str):
        with self._lock:
            now = self._ms()
            if self._state != "STOPPED":
                self._loss(reason if type(reason) is str and reason in _REASONS else "DEVICE_FAULT", now)
            return self._status(now)

    def simulate(self, scenario):
        if self._serial is not None or self._cameras is not None:
            raise ValueError("SIMULATION_ONLY")
        if type(scenario) is not str or scenario not in SCENARIOS:
            raise ValueError("SCENARIO")
        with self._lock:
            now = self._ms()
            if self._state != "STOPPED" and self._scenario != scenario:
                self._scenario = scenario
                if self._state == "OFFLINE":
                    # Changing the simulated environment never skips backoff.
                    self._epoch += 1
                else:
                    self._invalidate("STARTING", now, [])
            return self._status(now)

    def stop(self):
        with self._lock:
            now = self._ms()
            if self._state != "STOPPED":
                self._paused = False
                self._invalidate("STOPPED", now, [])
            return self._status(now)

"""Local single-writer ST-03 service. No automatic scanning, order creation, or production access."""

import os
import shutil
import threading
import time
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core.common import digest, now, utc
from pilot import field_record, field_station
from pilot.field_record import require
from pilot.live_devices import Devices
from pilot.live_log import (
    FLAGS,
    ID,
    RECORD,
    Journal,
    audit_attempt,
    directory,
    location,
    publish,
    result_row,
    safe,
)
from pilot.persist_service import locked
from pilot.ports import LIGHTS, PACKAGES
from pilot.verify_report import sign

INTERVAL = 0.2
HEARTBEAT = 30
# Includes disposable database and full copies of the two streams in the staging area.
MIN_FREE = 1024**3


def _space(home):
    require(shutil.disk_usage(home).free >= MIN_FREE, "DISK_LOW")


class Service:
    def __init__(self, home: Path, serial=None, cameras=None):
        self.home = location(home)
        self.serial = deepcopy(serial)
        self.cameras = deepcopy(cameras)
        self.real = serial is not None or cameras is not None
        self.profile = field_station._profile(serial, cameras, "NORMAL", "NORMAL")
        self.devices = Devices(self.serial, self.cameras)
        self.guard = threading.RLock()
        self.io = threading.Lock()
        self.job = threading.Lock()
        self.stopping = threading.Event()
        self.polls = 0
        self.last_write = 0.0
        self.bad = False
        self.pin = ""
        self.stack = ExitStack()
        self.journal: Journal
        self.thread: threading.Thread

    def __enter__(self):
        require(not self.stopping.is_set() and not hasattr(self, "thread"), "CLOSED")
        try:
            self.home.mkdir(parents=True, exist_ok=True)
            safe(self.home / "identity.lock")
            self.stack.enter_context(locked(self.home))
            if self.real:
                self.stack.enter_context(locked(Path(os.environ["LOCALAPPDATA"]) / "ShipPilotField"))
            _space(self.home)
            fresh = not (self.home / "journal.sqlite3").exists()
            if fresh:
                require({p.name for p in self.home.iterdir()} == {"identity.lock"}, "NOT_EMPTY")
            self.journal = Journal(self.home, fresh=fresh)
            safe(self.home / "attempts").mkdir(exist_ok=True)
            self.start_time = time.monotonic()
            self.journal.start(
                self.profile,
                dict(serial_simulated=self.serial is None, camera_simulated=self.cameras is None),
            )
            self.thread = threading.Thread(target=self._monitor, name="ST03-inventory", daemon=True)
            self.thread.start()
            return self
        except BaseException:
            self.stack.close()
            raise

    def __exit__(self, typ, exc, tb):
        self.stop()
        try:
            self.thread.join()
            with self.job, self.guard:
                if not self.bad and self.journal.pending is None:
                    self._remember(self.devices.snapshot(), True)
                    self.journal.audit()
                    self.pin = publish(self.home / "summary.json", self.journal.summary())
        finally:
            self.stack.close()
        if self.bad and typ is None:
            raise RuntimeError("JOURNAL_WRITE")

    def stop(self):
        self.stopping.set()
        self.devices.stop()

    def _save(self, kind, **body):
        try:
            self.journal.append(kind, **body)
        except BaseException:
            self.bad = True
            self.stop()
            raise

    def _remember(self, status, force=False):
        stamp = time.monotonic()
        if (
            force
            or status["state"] != self.journal.state
            or status["epoch"] != self.journal.epoch
            or stamp - self.last_write >= HEARTBEAT
        ):
            self._save(
                "MONITOR",
                state=status["state"],
                epoch=status["epoch"],
                issues=status["issues"],
                polls=self.polls,
                elapsed_ms=round((stamp - self.start_time) * 1000),
            )
            self.last_write = stamp

    def _monitor(self):
        try:
            while not self.stopping.is_set():
                if self.io.acquire(blocking=False):
                    try:
                        if not self.devices.snapshot()["retry_ms"]:
                            state = self.devices.poll()
                            with self.guard:
                                if not self.stopping.is_set():
                                    self.polls += 1
                                    self._remember(state)
                    finally:
                        self.io.release()
                self.stopping.wait(INTERVAL)
        except Exception:
            self.bad = True
            self.stop()

    def status(self):
        with self.guard:
            s = self.devices.snapshot()
            return dict(
                **s,
                boot=self.journal.boot,
                polls=self.polls,
                hold=self.journal.hold,
                active=(self.journal.pending or {}).get("attempt"),
                recoveries=self.journal.recoveries,
                stopped=self.stopping.is_set(),
                last=list(self.journal.finished)[-1:],
            )

    def wait(self, ready=True, timeout=45):
        deadline = time.monotonic() + timeout
        while not self.stopping.is_set() and time.monotonic() < deadline:
            s = self.status()
            if (s["ready"] and ready) or (not ready and s["state"] == "OFFLINE"):
                return s
            self.stopping.wait(0.05)
        raise RuntimeError("DEVICE_NOT_READY")

    def acknowledge(self, attempt):
        with self.guard:
            require(
                not self.stopping.is_set() and self.journal.hold == attempt and bool(attempt), "NO_HOLD"
            )
            self._save("ACK", attempt=attempt)

    def simulate(self, scenario):
        with self.io, self.guard:
            require(not self.stopping.is_set() and not self.journal.pending, "BUSY")
            return self.devices.simulate(scenario)

    def submit(
        self,
        attempt,
        *,
        boot,
        epoch,
        fault="NORMAL",
        visual="NORMAL",
        package=PACKAGES[0],
        light=LIGHTS[0],
        prompt=None,
    ):
        require(type(attempt) is str and ID.fullmatch(attempt), "BAD_COMMAND")
        require(type(boot) is int and type(epoch) is int, "BAD_GENERATION")
        require(package in PACKAGES and light in LIGHTS, "SCENE")
        field_station._profile(self.serial, self.cameras, fault, visual)
        request = digest(
            dict(profile=self.profile, fault=fault, visual=visual, package=package, light=light)
        )
        require(self.job.acquire(blocking=False), "BUSY")
        try:
            with self.guard:
                require(not self.stopping.is_set(), "CLOSED")
                previous = self.journal.requests.get(attempt)
                if previous:
                    require(request == previous["request"], "IDEMPOTENCY_CONFLICT")
                    old = self.journal.finished[attempt]
                    audit_attempt(self.home, previous, old)
                    return deepcopy(old["row"])
                require(boot == self.journal.boot, "STALE_BOOT")
                require(not self.journal.hold and self.journal.pending is None, "REVIEW_REQUIRED")
            if self.real:
                require(
                    callable(prompt)
                    and prompt(
                        "请确认 ST-03 已停单，测试标签 OUT-0081，毛重 2280 克，其中包装 180 克、冰袋 300 克。"
                        "本次原片将进入本机隔离订单并保留，镜头内不得有人员或买家信息。确认后回车。"
                    ),
                    "OPERATOR_CANCELLED",
                )
            _space(self.home)
            with self.io:
                state = self.devices.poll(force=True)
                with self.guard:
                    require(not self.stopping.is_set(), "CLOSED")
                    self.polls += 1
                    self._remember(state)
                    require(state["ready"] and epoch == state["epoch"], "DEVICE_CHANGED")
                    start = dict(
                        boot=boot, epoch=epoch, attempt=attempt, profile=self.profile, request=request
                    )
                    self._save("START", **start)
                folder = directory(self.home, attempt)
                folder.mkdir()
                report = dict(
                    **FLAGS,
                    **self.journal.flags,
                    format=RECORD,
                    attempt=attempt,
                    boot=boot,
                    epoch=epoch,
                    request=request,
                    profile_sha256=self.profile,
                    started=utc(now()),
                    scanned=False,
                    scan_at=None,
                    package=package,
                    light=light,
                    fault=fault,
                    visual=visual,
                    serial=None,
                    camera=None,
                    lane=None,
                    files={},
                    passed=False,
                    issues=[],
                )
                self._sample(report, folder, prompt)
            self._bind(report, folder)
            report["ended"] = utc(now())
            if report["ended"] < report["started"]:
                report["issues"].append("CLOCK_REVERSED")
            report["issues"] = list(dict.fromkeys(report["issues"]))
            report["passed"] = not report["issues"]
            state_name = "VERIFIED" if report["passed"] else "BLOCKED"
            reason = "" if report["passed"] else report["issues"][0]
            row = result_row(start, state_name, reason, report["ended"], report)
            pin = field_record.store(folder / "attempt.json", sign(Ed25519PrivateKey.generate(), report))
            entry = dict(row=row, pin=pin)
            audit_attempt(self.home, start, entry)
            with self.guard:
                self._save("FINISH", **entry)
            return deepcopy(row)
        except BaseException:
            if self.journal.pending:
                self.stop()
            raise
        finally:
            self.job.release()

    def _sample(self, report, folder, prompt):
        issues = report["issues"]
        try:
            status = self.devices.pause()
            if self.stopping.is_set():
                issues.append("STOP_REQUESTED")
                return
            if not status["paused"] or status["epoch"] != report["epoch"]:
                issues.append("DEVICE_CHANGED")
            else:
                field_station.sample(report, folder, self.serial, self.cameras, prompt, original=True)
            if not issues:
                lock = report["serial"]["parcel"]["scan_to_lock_ms"]
                if not all(
                    r["received_ms"] <= lock <= r["last_received_ms"] for r in report["camera"]["streams"]
                ):
                    issues.append("WEIGHT_OUTSIDE_VIDEO")
        except Exception:
            issues.append("LOCAL_IO")
        finally:
            report["files"] = field_record.file_index(folder)
        if self.stopping.is_set():
            issues.append("STOP_REQUESTED")
            return
        status = self.devices.resume()
        with self.guard:
            if self.stopping.is_set():
                issues.append("STOP_REQUESTED")
                return
            self.polls += 1
            if not status["ready"] or status["epoch"] != report["epoch"]:
                issues.append("DEVICE_CHANGED")
            if issues and status["ready"]:
                status = self.devices.fault(issues[0])
            self._remember(status)

    def _bind(self, report, folder):
        if not report["issues"] and not report["started"] <= report["scan_at"] <= utc(now()):
            report["issues"].append("CLOCK_REVERSED")
        if self.stopping.is_set():
            report["issues"].append("STOP_REQUESTED")
        if report["issues"]:
            return
        # Once submitted for local seal, let receipt verification and durable logging finish on stop.
        from pilot.live_lane import bind, verify

        lane = bind(folder, report)
        report["lane"] = lane
        if not lane["passed"]:
            report["issues"].extend(["BIND_FAILED", *lane["issues"]])
            return
        verify(folder, report, lane)


def next_parcel(service, **params):
    status = service.wait()
    return service.submit(uuid4().hex, boot=status["boot"], epoch=status["epoch"], **params)

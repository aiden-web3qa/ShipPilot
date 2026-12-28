"""One isolated RC-02 return at a time. Reconnect hardware, never resubmit a parcel."""

import os
import threading
import time
from copy import deepcopy
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core.common import now, utc
from pilot import rc_capture
from pilot.field_record import require, store
from pilot.live_log import ID, directory, publish, result_row, safe
from pilot.live_service import Service, _space
from pilot.net_wire import private_path
from pilot.persist_service import locked
from pilot.ports import LIGHTS, PACKAGES
from pilot.rc_log import (
    FORMAT,
    RECORD,
    REVIEW_CODES,
    SCOPE,
    SUMMARY,
    ReturnLog,
    archive_summary,
    audit_attempt,
    contents,
    needs_review,
    request_id,
)
from pilot.verify_report import sign


class ReturnService(Service):
    def __init__(self, home, serial=None, cameras=None):
        super().__init__(private_path(Path(home).absolute()), serial, cameras)
        self.profile = rc_capture.profile(self.serial, self.cameras)

    def __enter__(self):
        require(not self.stopping.is_set() and not hasattr(self, "thread"), "CLOSED")
        try:
            self.home.mkdir(parents=True, exist_ok=True)
            private_path(self.home / "identity.lock")
            self.stack.enter_context(locked(self.home))
            if self.real:
                field = private_path(Path(os.environ["LOCALAPPDATA"]) / "ShipPilotField")
                private_path(field / "identity.lock")
                self.stack.enter_context(locked(field))
            _space(self.home)
            fresh = not (self.home / "journal.sqlite3").exists()
            if fresh:
                require({p.name for p in self.home.iterdir()} == {"identity.lock"}, "NOT_EMPTY")
            else:
                private_path(self.home / "journal.sqlite3")
            self.journal = ReturnLog(self.home, fresh=fresh)
            safe(self.home / "attempts").mkdir(exist_ok=True)
            self.start_time = time.monotonic()
            if not fresh:
                require(self.profile == self.journal.profile, "CONFIG_CHANGED")
                archive_summary(self.home)
            self.journal.start(
                self.profile,
                dict(serial_simulated=not self.real, camera_simulated=not self.real, return_format=FORMAT),
            )
            self.thread = threading.Thread(target=self._monitor, name="RC02-inventory", daemon=True)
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
                    self.pin = publish(self.home / SUMMARY, self.journal.summary())
        finally:
            self.stack.close()
        if self.bad and typ is None:
            raise RuntimeError("JOURNAL_WRITE")

    def acknowledge(self, attempt, disposition=None):
        with self.guard:
            require(
                not self.stopping.is_set() and self.journal.hold == attempt and bool(attempt), "NO_HOLD"
            )
            require(disposition in REVIEW_CODES, "REVIEW_DECISION")
            self._audit(attempt)
            self._save("ACK", attempt=attempt, disposition=disposition)

    def _audit(self, key):
        audit_attempt(self.home, self.journal.requests[key], self.journal.finished[key], self.journal.flags)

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
        require(fault in rc_capture.SCENARIOS and visual in rc_capture.VISUALS, "SCENARIO")
        require(not self.real or fault == visual == "NORMAL", "SIMULATION_ONLY")
        request = request_id(self.profile, fault, visual, package, light)
        require(self.job.acquire(blocking=False), "BUSY")
        try:
            with self.guard:
                require(not self.stopping.is_set(), "CLOSED")
                prior = self.journal.requests.get(attempt)
                if prior:
                    require(request == prior["request"], "IDEMPOTENCY_CONFLICT")
                    require(attempt in self.journal.finished, "BUSY")
                    self._audit(attempt)
                    return deepcopy(self.journal.finished[attempt]["row"])
                require(boot == self.journal.boot, "STALE_BOOT")
                require(not self.journal.hold and self.journal.pending is None, "REVIEW_REQUIRED")
            require(not self.real or callable(prompt), "OPERATOR_REQUIRED")
            require(self.profile == rc_capture.profile(self.serial, self.cameras), "CONFIG_CHANGED")
            _space(self.home)
            with self.io:
                status = self.devices.poll(force=True)
                with self.guard:
                    require(not self.stopping.is_set(), "CLOSED")
                    self.polls += 1
                    self._remember(status)
                    require(status["ready"] and epoch == status["epoch"], "DEVICE_CHANGED")
                    start = dict(
                        boot=boot, epoch=epoch, attempt=attempt, profile=self.profile, request=request
                    )
                    self._save("START", **start)
                folder = directory(self.home, attempt)
                folder.mkdir()
                report = dict(
                    **SCOPE,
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
                    inspection_simulated=True,
                    platform_connected=False,
                )
                self._sample(report, folder, prompt)
            self._bind(report, folder)
            report["ended"] = utc(now())
            if report["ended"] < report["started"]:
                report["issues"].append("CLOCK_REVERSED")
            report["issues"] = list(dict.fromkeys(report["issues"]))
            report["passed"] = not report["issues"]
            state = "VERIFIED" if report["passed"] else "BLOCKED"
            reason = "" if report["passed"] else report["issues"][0]
            row = result_row(start, state, reason, report["ended"], report)
            pin = store(folder / "attempt.json", sign(Ed25519PrivateKey.generate(), report))
            entry = dict(row=row, pin=pin, review=needs_review(report), archive=contents(folder))
            audit_attempt(self.home, start, entry, self.journal.flags)
            with self.guard:
                self._save("FINISH", **entry)
            return deepcopy(row)
        except BaseException:
            # START without FINISH must be reconciled on restart. Never try the command twice.
            if self.journal.pending:
                self.stop()
            raise
        finally:
            self.job.release()

    def _sample(self, report, folder, prompt):
        issues = report["issues"]
        state = self.devices.pause()
        if not state["paused"] or state["epoch"] != report["epoch"]:
            issues.append("DEVICE_CHANGED")
        elif not self.stopping.is_set():
            rc_capture.sample(
                report, folder, self.serial, self.cameras, prompt, cancelled=self.stopping.is_set
            )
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
            if issues and status["ready"] and "OPERATOR_CANCELLED" not in issues:
                status = self.devices.fault(issues[0])
            self._remember(status)

    def _bind(self, report, folder):
        if report["issues"]:
            return
        rc_capture.validate(folder, report)
        if not report["started"] <= report["scan_at"] <= utc(now()):
            report["issues"].append("CLOCK_REVERSED")
            return
        if self.stopping.is_set():
            report["issues"].append("STOP_REQUESTED")
            return
        # From here onwards let a started seal finish. An exception leaves a review hold.
        from pilot import rc_business

        lane = rc_business.bind(folder, report)
        report["lane"] = lane
        if not lane["passed"]:
            report["issues"].extend(["BIND_FAILED", *lane["issues"]])
            return
        require(rc_business.verify(folder, report, lane) is not False, "BIND_FAILED")

"""Run the WH1 listener with an independent snapshot worker and local health reporting."""

import argparse
import sqlite3
import sys
import threading
from datetime import datetime
from pathlib import Path

from core.common import Problem, require
from pilot import dr_archive as archive
from pilot import net_hub as hub
from pilot import net_server as server
from pilot import net_wire as wire
from pilot.persist_archive import atomic, encode

RECORD = "runtime.json"
STALE = 15
CODES = ("STARTING", "RUNNING", "STOPPED", "FAILED", "STALE", "DEGRADED", "UNKNOWN")


def configured(home):
    return any(
        (home / name).exists() or (home / name).is_symlink()
        for name in (
            "backup.json",
            "backup-status.json",
            "recovered.flag",
            "rotate.pending",
            "recovery.pending",
            RECORD,
        )
    )


def preflight(home):
    info = server.check(home)
    wire.private_path(home / RECORD)
    require(archive.status(home)["enabled"], 409, "DR_NOT_CONFIGURED")
    archive.witness(home)
    return info


def _unknown():
    return dict(state="UNKNOWN", at=0, last_success=0, next_due=0, failures=0, expires=0, ready=False)


def _public(row, now):
    # Never expose local paths, certificate material or backup identifiers to the desk.
    view = _unknown()
    for field in ("at", "last_success", "next_due", "failures", "expires"):
        value = row[field]
        if type(value) is not int or not 0 <= value < 2**53:
            return _unknown()
        view[field] = value
    state = row["state"]
    if state not in CODES:
        return _unknown()
    if state not in ("STOPPED", "FAILED") and not 0 <= now - view["at"] <= STALE:
        state = "STALE"
    if state == "RUNNING" and not (
        0 < view["last_success"] <= now < view["expires"]
        and now <= view["next_due"] + 60
        and not view["failures"]
    ):
        state = "DEGRADED"
    view.update(state=state, ready=state == "RUNNING")
    return view


def health(home, stamp=None):
    if not configured(home):
        return None
    try:
        if any(
            (home / name).exists() or (home / name).is_symlink()
            for name in ("rotate.pending", "recovery.pending")
        ):
            return _unknown()
        row = wire.load(home / RECORD)
        status = archive.status(home)
        if (
            not status["enabled"]
            or status["owner"] != row["owner"]
            or row["pin"] != hub.profile(home)["fingerprint"]
        ):
            return _unknown()
        if status["failures"] and row["state"] == "RUNNING":
            row["failures"] = status["failures"]
        return _public(row, hub.seconds() if stamp is None else stamp)
    except (Problem, OSError, ValueError, KeyError, TypeError):
        return _unknown()


class Watch:
    def __init__(self, home, stop, ready):
        self.home = home
        self.stop = stop
        self.ready = ready
        self.done = threading.Event()
        self.record = wire.private_path(home / RECORD)
        self.worker = threading.Thread(target=self._backup, daemon=True, name="WH1-automatic-backup")
        self.pin = self.owner = ""
        self.expires = 0
        self.start_time = 0
        self.last_write = 0
        self.state = ""
        self.catalog = dict(last_success=0, next_due=0, failures=0)
        self.transitions: list[dict] = []

    def _publish(self, state):
        stamp = hub.seconds()
        if self.state != state:
            self.transitions = (self.transitions + [dict(at=stamp, state=state)])[-24:]
        elif 0 <= stamp - self.last_write < 3:
            return
        entry = dict(
            **self.catalog,
            at=stamp,
            pin=self.pin,
            owner=self.owner,
            expires=self.expires,
            started=self.start_time,
            state=state,
            history=self.transitions,
        )
        wire.private_path(self.record)
        atomic(self.record, encode(entry))
        self.last_write, self.state = stamp, state

    def _backup(self):
        while not self.done.is_set():
            try:
                archive.tick(self.home)
                status = archive.witness(self.home)
                require(self.owner == status["owner"], 503, "DR_BACKUP")
                self.catalog = {k: status[k] for k in ("last_success", "next_due", "failures")}
            except Exception:
                # Preserve the last known good point. Never put tracebacks or key paths on the desk.
                self.catalog = dict(self.catalog, failures=max(1, self.catalog["failures"]))
            if self.done.wait(3):
                return

    def starting(self, info):
        self.owner = archive.status(self.home)["owner"]
        self.pin = info["fingerprint"]
        self.expires = int(datetime.fromisoformat(info["expires"]).timestamp())
        self.start_time = hub.seconds()
        if self.record.exists():
            try:
                for item in wire.load(self.record)["history"][-22:]:
                    if type(item["at"]) is int and item["state"] in CODES:
                        self.transitions.append(dict(state=item["state"], at=item["at"]))
            except (Problem, KeyError, OSError, TypeError, ValueError):
                self.transitions.clear()
        self._publish("STARTING")

    def started(self, info):
        if self.stop.is_set():
            return
        self.worker.start()
        self.ready()

    def pulse(self, failures):
        require(self.worker.is_alive(), 503, "DR_WORKER_STOPPED")
        require(hub.seconds() < self.expires, 503, "NET_CERT")
        state = "RUNNING"
        if failures or self.catalog["failures"]:
            state = "DEGRADED"
        elif not self.catalog["last_success"]:
            state = "STARTING"
        elif not self.catalog["last_success"] <= hub.seconds() <= self.catalog["next_due"] + 60:
            state = "DEGRADED"
        self._publish(state)

    def finish(self, failed):
        self.done.set()
        if self.worker.is_alive():
            self.worker.join(15)
        failed = failed or self.worker.is_alive() or not self.stop.is_set()
        if self.pin:
            self._publish("FAILED" if failed else "STOPPED")
        require(not failed, 503, "DR_RUNTIME")


def run(home, stop, ready):
    preflight(home)
    if stop.is_set():
        return
    server.serve(home, lifecycle=Watch(home, stop, ready))


def foreground(home, console):
    stop = threading.Event()

    def command():
        for line in sys.stdin:
            if line.strip() == "stop":
                break
        stop.set()

    def announce():
        server.emit(dict(listening=True, managed=True, simulated=True, production_open=False))
        if console:
            threading.Thread(target=command, daemon=True).start()

    run(home, stop, announce)


def main():
    parser = argparse.ArgumentParser(description="WH1 中央服务和自动备份")
    parser.add_argument("--home", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--console", action="store_true")
    mode.add_argument("--status", action="store_true")
    args = parser.parse_args()
    try:
        if args.status:
            wire.private_path(args.home)
            view = health(args.home)
            require(view is not None, 409, "DR_NOT_CONFIGURED")
            server.emit(view)
            return 0 if view and view["ready"] else 3
        foreground(args.home, args.console)
        return 0
    except (Problem, ValueError, KeyError, OSError, RuntimeError, sqlite3.Error) as exc:
        server.emit(dict(error=exc.code if isinstance(exc, Problem) else "DR_RUNTIME"))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

"""Durable local journal for the isolated ST-03 original-media bench. One writer per directory."""

import hashlib
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from core.common import decode, digest, now, utc
from pilot.field_record import HEX, file_index, read_file, require, store
from pilot.verify_report import sign

FORMAT = "station-service/1"
RECORD = "station-attempt/1"
ID = re.compile("[0-9a-f]{32}")
ZERO = "0" * 64
STATES = ("STARTING", "VERIFYING", "READY", "OFFLINE", "STOPPED")
FLAGS = dict(station="ST-03", simulated=True, field_signed=False, production_open=False)


def safe(path):
    require(not path.is_symlink() and not path.is_junction(), "UNSAFE_PATH")
    return path


def location(root):
    absolute = root.absolute()
    for parent in (*absolute.parents, absolute):
        safe(parent)
    return absolute


def publish(path, value):
    """Replace the last public summary atomically. Never overwrite an individual attempt."""
    tmp = path.with_name(uuid4().hex + ".writing")
    pin = store(tmp, sign(Ed25519PrivateKey.generate(), value))
    os.replace(tmp, safe(path))
    return pin


def unpack(path, pin, limit):
    raw = read_file(safe(path), limit)
    require(HEX.fullmatch(pin) and hashlib.sha256(raw).hexdigest() == pin, "REPORT_MISMATCH")
    try:
        packet = decode(raw)
        doc = packet["report"]
        require(raw == rfc8785.dumps(packet) and digest(doc) == packet["sha256"])
        public = bytes.fromhex(packet["public_key"])
        require(hashlib.sha256(public).hexdigest() == packet["fingerprint"])
        Ed25519PublicKey.from_public_bytes(public).verify(
            bytes.fromhex(packet["signature"]), bytes.fromhex(packet["sha256"])
        )
        require(all(doc[k] is v if type(v) is bool else doc[k] == v for k, v in FLAGS.items()))
        return doc
    except (ValueError, TypeError, KeyError, InvalidSignature) as exc:
        raise ValueError("BAD_PACKET") from exc


def directory(home, attempt):
    require(ID.fullmatch(attempt), "BAD_ATTEMPT")
    return safe(safe(home / "attempts") / attempt)


def result_row(start, state, reason, at, report=None):
    files = report["files"] if report else {}
    proof = report["lane"]["evidence"] if state == "VERIFIED" and report else {}
    return dict(
        attempt=start["attempt"],
        epoch=start["epoch"],
        state=state,
        reason=reason,
        top=files.get("top.ts", ""),
        side=files.get("side.ts", ""),
        at=at,
        manifest=proof.get("manifest_sha256", ""),
        receipt=proof.get("receipt_id", ""),
        net_g=proof.get("net_g"),
    )


def audit_attempt(home, start, finish):
    row = finish["row"]
    folder = directory(home, start["attempt"])
    if row["state"] == "INTERRUPTED":
        require(row == result_row(start, "INTERRUPTED", "INTERRUPTED", row["at"]) and not finish["pin"])
        return
    report = unpack(folder / "attempt.json", finish["pin"], 1024 * 1024)
    require(
        report["format"] == RECORD
        and report["attempt"] == start["attempt"]
        and report["boot"] == start["boot"]
        and report["epoch"] == start["epoch"]
        and report["profile_sha256"] == start["profile"]
        and report["request"] == start["request"],
        "WRONG_SESSION",
    )
    scan = safe(folder / "scan.json")
    if report["scanned"]:
        expected = rfc8785.dumps({"attempt": start["attempt"], "at": report["scan_at"]})
        require(read_file(scan, 1024) == expected, "SCAN_MISMATCH")
    else:
        require(report["scan_at"] is None and not scan.exists(), "UNEXPECTED_SCAN")
    require(report["files"] == file_index(folder), "ORIGINAL_CHANGED")
    require(report["passed"] is (not report["issues"]), "BAD_OUTCOME")
    state = "VERIFIED" if report["passed"] else "BLOCKED"
    reason = "" if report["passed"] else report["issues"][0]
    require(row == result_row(start, state, reason, report["ended"], report), "ROW_MISMATCH")
    if report["passed"]:
        from pilot.live_lane import verify

        verify(folder, report, report["lane"])


@contextmanager
def database(home, *, fresh=False):
    file = safe(home / "journal.sqlite3")
    for suffix in ("-journal", "-wal", "-shm"):
        safe(home / (file.name + suffix))
    if fresh:
        require(not file.exists(), "ALREADY_EXISTS")
    else:
        require(file.is_file(), "NO_JOURNAL")
    with closing(sqlite3.connect(file, timeout=3)) as db:
        db.execute("pragma synchronous=FULL")
        if fresh:
            with db:
                db.execute(
                    "create table events(seq integer primary key, data blob not null, hash text not null)"
                )
        yield db


class Journal:
    """Each command has one durable START and at most one outcome, including crash recovery."""

    def __init__(self, home: Path, fresh=False):
        self.home = location(home)
        self.seq = self.boot = self.polls = self.recoveries = self.elapsed = 0
        self.head = ZERO
        self.profile = ""
        self.state = "STOPPED"
        self.pending: dict | None = None
        self.hold = ""
        self.requests: dict[str, dict] = {}
        self.finished: dict[str, dict] = {}
        self.flags: dict = {}
        self.faulted = False
        self.epoch = 0
        last = safe(home / "summary.json")
        previous = None
        if not fresh and last.exists():
            pin = hashlib.sha256(read_file(last, 128 * 1024)).hexdigest()
            previous = unpack(last, pin, 128 * 1024)
        with database(home, fresh=fresh) as db:
            require(db.execute("pragma quick_check").fetchone() == ("ok",), "JOURNAL_DAMAGED")
            for seq, raw, token in db.execute("select seq,data,hash from events order by seq"):
                doc = decode(raw)
                require(
                    seq == self.seq + 1 == doc["seq"]
                    and doc["prev"] == self.head
                    and digest(doc) == token
                    and rfc8785.dumps(doc) == raw,
                    "JOURNAL_CHANGED",
                )
                self._accept(doc)
                self.seq, self.head = seq, token
                if previous and seq == previous["events"]:
                    require(previous == self.summary(previous["generated_at"]), "SUMMARY_CHANGED")
                    previous = None
        require(previous is None, "JOURNAL_TRUNCATED")
        if not fresh:
            require(self.boot > 0, "NO_BOOT")
            self.audit()

    def audit(self):
        base = safe(self.home / "attempts")
        if base.exists():
            require(all(p.name in self.requests for p in base.iterdir()), "UNTRACKED_ATTEMPT")
        for key, entry in self.finished.items():
            audit_attempt(self.home, self.requests[key], entry)

    def _accept(self, doc):
        kind = doc["kind"]
        body = doc["body"]
        boot = doc["boot"]
        if kind == "BOOT":
            require(
                boot == self.boot + 1
                and (not self.profile or (self.profile == body["profile"] and self.flags == body["flags"])),
                "CONFIG_CHANGED",
            )
            self.profile = body["profile"]
            self.epoch = 0
            self.flags = body["flags"]
            self.state = "STARTING"
            self.boot = boot
            self.faulted = False
            self.elapsed = self.polls = self.recoveries = 0
            return
        require(boot == self.boot > 0 and self.state != "STOPPED", "STALE_BOOT")
        if kind == "MONITOR":
            state = body["state"]
            require(type(body["epoch"]) is int and body["epoch"] >= self.epoch, "STALE_DEVICE")
            require(state in STATES and body["polls"] >= self.polls and body["elapsed_ms"] >= self.elapsed)
            require(state != "STOPPED" or self.pending is None, "OPEN_CAPTURE")
            self.epoch = body["epoch"]
            if state == "OFFLINE":
                self.faulted = True
            elif self.faulted and state == "READY":
                self.recoveries += 1
                self.faulted = False
            self.state, self.polls, self.elapsed = state, body["polls"], body["elapsed_ms"]
        elif kind == "START":
            require(self.pending is None and not self.hold and self.state == "READY", "NOT_READY")
            key = body["attempt"]
            require(
                ID.fullmatch(key)
                and key not in self.requests
                and body["boot"] == self.boot
                and body["profile"] == self.profile
                and body["epoch"] == self.epoch
                and HEX.fullmatch(body["request"]),
                "BAD_COMMAND",
            )
            self.pending = body
            self.requests[key] = body
        elif kind == "FINISH":
            row = body["row"]
            require(
                self.pending
                and row["attempt"] == self.pending["attempt"]
                and row["epoch"] == self.pending["epoch"]
                and row["state"] in ("VERIFIED", "BLOCKED", "INTERRUPTED"),
                "STALE_ATTEMPT",
            )
            if row["state"] == "INTERRUPTED":
                self.hold = row["attempt"]
            else:
                require(
                    self.pending is not None
                    and self.pending["boot"] == self.boot
                    and HEX.fullmatch(body["pin"]),
                    "BAD_BINDING",
                )
            self.finished[row["attempt"]] = body
            self.pending = None
        elif kind == "ACK":
            require(self.hold and body["attempt"] == self.hold, "NO_HOLD")
            self.hold = ""
        else:
            raise ValueError("UNKNOWN_EVENT")

    def append(self, kind, **body):
        doc = dict(
            seq=self.seq + 1,
            prev=self.head,
            kind=kind,
            boot=self.boot + int(kind == "BOOT"),
            at=utc(now()),
            body=body,
        )
        token = digest(doc)
        raw = rfc8785.dumps(doc)
        with database(self.home) as db, db:
            db.execute("begin immediate")
            tail = db.execute("select seq,hash from events order by seq desc limit 1").fetchone()
            require((tail or (0, ZERO)) == (self.seq, self.head), "STALE_WRITER")
            db.execute("insert into events values(?,?,?)", (doc["seq"], raw, token))
            self._accept(doc)
        self.seq, self.head = doc["seq"], token

    def start(self, profile, flags):
        if self.profile:
            require(profile == self.profile and flags == self.flags, "CONFIG_CHANGED")
        self.append("BOOT", profile=profile, flags=flags)
        if self.pending:
            row = result_row(self.pending, "INTERRUPTED", "INTERRUPTED", utc(now()))
            self.append("FINISH", row=row, pin="")

    def summary(self, at=None):
        rows = [entry["row"] for entry in self.finished.values()]
        return dict(
            **FLAGS,
            **self.flags,
            format=FORMAT,
            generated_at=at or utc(now()),
            boot=self.boot,
            state=self.state,
            attempts=len(rows),
            verified=sum(r["state"] == "VERIFIED" for r in rows),
            blocked=sum(r["state"] == "BLOCKED" for r in rows),
            interrupted=sum(r["state"] == "INTERRUPTED" for r in rows),
            recoveries=self.recoveries,
            polls=self.polls,
            elapsed_ms=self.elapsed,
            events=self.seq,
            hold=self.hold,
            head=self.head,
            rows=rows[-12:][::-1],
        )


def verify_run(home, pin):
    doc = unpack(location(home) / "summary.json", pin, 128 * 1024)
    journal = Journal(home)
    require(not journal.pending and doc == journal.summary(doc["generated_at"]), "SUMMARY_CHANGED")
    require(doc["state"] == "STOPPED", "UNFINISHED_RUN")
    return doc

"""RC-02 original-media log. Share the event writer, never an ST-03 session."""

import hashlib
import os
from pathlib import Path
from uuid import uuid4

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from core.common import decode, digest, now, utc
from pilot.field_record import HEX, file_index, read_file, require
from pilot.live_log import Journal, directory, location, result_row, safe
from pilot.net_wire import private_path

SCOPE = dict(station="RC-02", simulated=True, field_signed=False, production_open=False)
FORMAT = "return-station/1"
RECORD = "return-attempt/1"
SUMMARY = "return-summary.json"
REVIEW_CODES = {"ISOLATED", "RECONCILED"}


def unpack(path, pin, kind):
    raw = read_file(safe(path), 2 * 1024**2)
    require(HEX.fullmatch(pin) and hashlib.sha256(raw).hexdigest() == pin, "REPORT_MISMATCH")
    try:
        packet = decode(raw)
        doc = packet["report"]
        public = bytes.fromhex(packet["public_key"])
        require(raw == rfc8785.dumps(packet) and digest(doc) == packet["sha256"])
        require(hashlib.sha256(public).hexdigest() == packet["fingerprint"])
        Ed25519PublicKey.from_public_bytes(public).verify(
            bytes.fromhex(packet["signature"]), bytes.fromhex(packet["sha256"])
        )
        require(
            doc["format"] == kind
            and all(doc[k] is v if type(v) is bool else doc[k] == v for k, v in SCOPE.items())
        )
        return doc
    except (KeyError, TypeError, ValueError, InvalidSignature) as exc:
        raise ValueError("BAD_PACKET") from exc


def contents(folder):
    """Keep partial files after a crash. Only open regular files in this attempt."""
    if not safe(folder).exists():
        return digest(None)
    require(folder.is_dir(), "UNSAFE_FILE")
    entries = {}

    def visit(parent, depth):
        require(depth <= 4, "UNSAFE_FILE")
        for child in parent.iterdir():
            safe(child)
            key = child.relative_to(folder).as_posix()
            require(len(entries) < 128, "UNSAFE_FILE")
            if child.is_dir():
                entries[key] = None
                visit(child, depth + 1)
            else:
                stat = child.stat()
                require(
                    child.is_file() and stat.st_nlink == 1 and stat.st_size <= 256 * 1024**2, "UNSAFE_FILE"
                )
                with child.open("rb") as stream:
                    entries[key] = hashlib.file_digest(stream, "sha256").hexdigest()

    visit(folder, 0)
    return digest(entries)


def request_id(profile, fault, visual, package, light):
    return digest(
        dict(station="RC-02", profile=profile, fault=fault, visual=visual, package=package, light=light)
    )


def audit_attempt(home, start, finish, flags):
    folder = directory(home, start["attempt"])
    row = finish["row"]
    if row["state"] == "INTERRUPTED":
        require(not finish["pin"] and row == result_row(start, "INTERRUPTED", "INTERRUPTED", row["at"]))
        require(contents(folder) == finish["archive"], "RESIDUE_CHANGED")
        return
    report = unpack(folder / "attempt.json", finish["pin"], RECORD)
    require(
        report["attempt"] == start["attempt"]
        and report["boot"] == start["boot"]
        and report["epoch"] == start["epoch"]
        and report["profile_sha256"] == start["profile"]
        and report["request"]
        == start["request"]
        == request_id(
            start["profile"], report["fault"], report["visual"], report["package"], report["light"]
        )
        and report["serial_simulated"] is flags["serial_simulated"]
        and report["camera_simulated"] is flags["camera_simulated"],
        "WRONG_SESSION",
    )
    scan = safe(folder / "scan.json")
    if report["scanned"]:
        expected = dict(attempt=start["attempt"], at=report["scan_at"], station="RC-02", tracking="IN-9016")
        require(read_file(scan, 2048) == rfc8785.dumps(expected), "SCAN_MISMATCH")
    else:
        require(report["scan_at"] is None and not scan.exists(), "UNEXPECTED_SCAN")
    require(report["files"] == file_index(folder), "ORIGINAL_CHANGED")
    require(report["passed"] is (not report["issues"]), "BAD_OUTCOME")
    state = "VERIFIED" if report["passed"] else "BLOCKED"
    reason = "" if report["passed"] else report["issues"][0]
    require(row == result_row(start, state, reason, report["ended"], report), "ROW_MISMATCH")
    require(finish["review"] is needs_review(report), "REVIEW_CHANGED")
    require(contents(folder) == finish["archive"], "ARCHIVE_CHANGED")
    if report["passed"]:
        from pilot import rc_business, rc_capture

        require(report["started"] <= report["scan_at"] <= report["ended"], "CLOCK_REVERSED")
        rc_capture.validate(folder, report)
        require(rc_business.verify(folder, report, report["lane"]) is not False, "BIND_FAILED")


def needs_review(report):
    return bool(report["issues"] and (report["scanned"] or report["files"] or report["lane"]))


class ReturnLog(Journal):
    """Replay the same bounded event machine, plus return-specific review holds."""

    def __init__(self, home: Path, fresh=False, history=None):
        self.history = history
        self.historical_view = None
        home = private_path(home.absolute())
        require(not safe(home / "summary.json").exists(), "WRONG_STATION")
        self.checkpoint = None
        self.reviews = {}
        self.faults = {}
        self.bindings = set()
        self.total_reconnects = 0
        marker = safe(home / SUMMARY)
        if not fresh and marker.exists():
            pin = hashlib.sha256(read_file(marker, 2 * 1024**2)).hexdigest()
            self.checkpoint = unpack(marker, pin, FORMAT)
        super().__init__(home, fresh)
        self._anchor()
        require(self.checkpoint is None, "JOURNAL_TRUNCATED")

    def _anchor(self):
        if self.history and self.history["events"] == self.seq:
            require(self.history == self.summary(self.history["generated_at"]), "HISTORY_CHANGED")
            self.historical_view = (dict(self.finished), dict(self.reviews))
            self.history = None
        previous = self.checkpoint
        if previous and previous["events"] == self.seq:
            require(previous == self.summary(previous["generated_at"]), "SUMMARY_CHANGED")
            self.checkpoint = None

    def _accept(self, doc):
        self._anchor()
        kind, body = doc["kind"], doc["body"]
        if kind == "BOOT":
            require(
                body["flags"].get("return_format") == FORMAT
                and type(body["flags"]["serial_simulated"]) is bool
                and body["flags"]["camera_simulated"] is body["flags"]["serial_simulated"],
                "WRONG_STATION",
            )
        if kind == "ACK":
            require(body["disposition"] in REVIEW_CODES, "REVIEW_DECISION")
        prior = self.recoveries
        super()._accept(doc)
        if kind == "MONITOR":
            if self.recoveries > prior:
                self.total_reconnects += 1
            for issue in body["issues"]:
                self.faults[issue] = self.faults.get(issue, 0) + 1
        if kind == "FINISH":
            row = body["row"]
            require(HEX.fullmatch(body["archive"]), "BAD_ARCHIVE")
            if row["state"] == "VERIFIED":
                require(row["receipt"] and row["receipt"] not in self.bindings, "RECEIPT_REUSED")
                self.bindings.add(row["receipt"])
            if body["review"]:
                self.hold = row["attempt"]
        if kind == "ACK":
            self.reviews[body["attempt"]] = dict(at=doc["at"], disposition=body["disposition"])

    def start(self, profile, flags):
        require(not self.profile or self.profile == profile and flags == self.flags, "CONFIG_CHANGED")
        self.append("BOOT", profile=profile, flags=flags)
        if self.pending:
            row = result_row(self.pending, "INTERRUPTED", "INTERRUPTED", utc(now()))
            folder = directory(self.home, self.pending["attempt"])
            self.append("FINISH", row=row, pin="", review=True, archive=contents(folder))

    def audit(self):
        base = safe(self.home / "attempts")
        if base.exists():
            require(
                all(safe(p).is_dir() and p.name in self.requests for p in base.iterdir()),
                "UNTRACKED_ATTEMPT",
            )
        for key, entry in self.finished.items():
            audit_attempt(self.home, self.requests[key], entry, self.flags)

    def summary(self, at=None):
        summary = super().summary(at)
        summary.update(
            station="RC-02",
            format=FORMAT,
            reviewed=len(self.reviews),
            review_digest=digest(self.reviews),
            reconnects_total=self.total_reconnects,
            fault_observations=self.faults.copy(),
            rows_digest=digest(list(self.finished.values())),
        )
        return summary


def archive_summary(home):
    # Preserve the last signed head before a new boot, including after an interrupted run.
    marker = safe(home / SUMMARY)
    if not marker.exists():
        return
    raw = read_file(marker, 2 * 1024**2)
    pin = hashlib.sha256(raw).hexdigest()
    unpack(marker, pin, FORMAT)
    base = safe(home / "history")
    base.mkdir(exist_ok=True)
    target = safe(base / (pin + ".json"))
    if target.exists():
        require(read_file(target, 2 * 1024**2) == raw, "HISTORY_CHANGED")
        return
    stage = base / (uuid4().hex + ".writing")
    with stage.open("xb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    os.rename(stage, target)


def verified_state(home, pin, *, historical=False):
    home = location(private_path(Path(home).absolute()))
    require(type(pin) is str and HEX.fullmatch(pin), "WRONG_PIN")
    marker = safe(home / "history") / (pin + ".json") if historical else home / SUMMARY
    doc = unpack(marker, pin, FORMAT)
    require(doc["state"] == "STOPPED", "UNFINISHED_RUN")
    log = ReturnLog(home, history=doc if historical else None)
    if historical:
        require(log.historical_view is not None and log.seq > doc["events"], "HISTORY_CHANGED")
        return doc, *log.historical_view
    require(not log.pending and doc == log.summary(doc["generated_at"]), "SUMMARY_CHANGED")
    return doc, log.finished, log.reviews


def verify_run(home, pin, *, historical=False):
    return verified_state(home, pin, historical=historical)[0]

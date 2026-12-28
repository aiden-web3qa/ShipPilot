"""Compare an independently held WH1 receipt list and audit prefix before cutover."""

import argparse
import json
import os
import sqlite3
from hashlib import sha256
from pathlib import Path

from core.common import Problem, decode, require
from pilot import dr_archive_db as checks
from pilot import net_hub as hub
from pilot import net_wire as wire
from pilot.persist_archive import atomic, encode, hashfile
from pilot.persist_service import locked

REPORT = "compare-status.json"
LIMIT = 64 * 1024 * 1024


def guard_report(home, archive_id):
    path = wire.private_path(home / REPORT)
    require(path.is_file(), 409, "DR_COMPARE_REQUIRED")
    report = wire.load(path)
    require(
        report.get("archive_id") == archive_id
        and report.get("matched") is True
        and wire.hexkey(report.get("sha256")),
        409,
        "DR_DIFFERENCE",
    )


def _digest(rows):
    value = sha256()
    for row in rows:
        value.update(encode(list(row)) + b"\n")
    return value.hexdigest()


def _index(c, revision):
    events = c.execute("select * from net_log where revision<=? order by revision", (revision,))
    ledger = _digest(events)
    proofs = {}
    pending = {}
    for job in c.execute("select * from net_job order by id"):
        if job["stage"] == "DONE":
            value = hub.verify(c, job["receipt"])
            proofs[job["receipt"]] = sha256(encode(value)).hexdigest()
        else:
            pending[job["id"]] = sha256(encode([job["station"], job["parcel"]])).hexdigest()
    from pilot.unified_hub import audit

    for committed, attempt, fingerprint in audit(c):
        require(attempt not in proofs and attempt not in pending, 409, "DR_INVENTORY")
        (proofs if committed else pending)[attempt] = fingerprint
    return dict(ledger=ledger, proofs=proofs, pending=pending)


def inventory(home, out):
    wire.private_path(home)
    wire.private_path(out)
    require(not out.is_relative_to(home) and out.parent.is_dir() and not out.exists(), 409, "DR_PATH")
    with checks.database(home / hub.DB) as c:
        from pilot.dr_archive import guard

        guard(home, c)
        require(not (home / "rotate.pending").exists(), 409, "NET_ROTATING")
        meta = checks.inspect(c)
        require(hub.profile(home)["fingerprint"] == meta["fingerprint"], 409, "DR_DATABASE")
        return write_index(c, meta, out)


def write_index(c, meta, out):
    revision = meta["revision"]
    index = _index(c, revision)
    payload = encode(
        dict(
            format="WH1-receipts/1",
            at=hub.seconds(),
            pin=meta["fingerprint"],
            revision=revision,
            **index,
        )
    )
    require(len(payload) <= LIMIT, 413, "DR_SIZE")
    with out.open("xb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    return dict(
        sha256=sha256(payload).hexdigest(),
        receipts=len(index["proofs"]),
        pending=len(index["pending"]),
        revision=revision,
    )


def _diff(expected, actual):
    require(
        isinstance(expected, dict)
        and all(wire.hexkey(k, 32) and wire.hexkey(v) for k, v in expected.items()),
        422,
        "DR_INVENTORY",
    )
    return dict(
        missing=sorted(expected.keys() - actual.keys()),
        extra=sorted(actual.keys() - expected.keys()),
        changed=sorted(k for k in expected.keys() & actual.keys() if expected[k] != actual[k]),
    )


def compare(home, reference, expect):
    wire.private_path(home)
    wire.private_path(home / "identity.lock")
    require(home.is_dir(), 409, "DR_PATH")
    with locked(home):
        marker = wire.load(home / "recovery.pending")
        require(marker["isolated"] is True, 409, "DR_ISOLATED")
        path = wire.private_path(home / REPORT)
        blocked = dict(archive_id=marker["archive_id"], matched=False)
        atomic(path, encode(blocked))
        require(
            wire.private_path(reference).is_file() and reference.stat().st_size <= LIMIT,
            409,
            "DR_INVENTORY",
        )
        buf = reference.read_bytes()
        require(wire.hexkey(expect) and sha256(buf).hexdigest() == expect, 409, "DR_DIGEST")
        source = decode(buf)
        require(
            isinstance(source, dict)
            and source.get("format") == "WH1-receipts/1"
            and type(source.get("revision")) is int
            and 0 <= source["revision"] < 2**63
            and wire.hexkey(source.get("ledger"))
            and wire.hexkey(source.get("pin")),
            422,
            "DR_INVENTORY",
        )
        db = wire.private_path(home / hub.DB)
        require(hashfile(db) == marker["database_sha256"], 409, "DR_ISOLATED")
        with checks.database(db) as c:
            checks.inspect(c, allow_pending=True)
            row = c.execute("select * from dr_recovery order by rowid desc limit 1").fetchone()
            require(
                row and not row["activated"] and row["archive"] == marker["archive_id"], 409, "DR_ISOLATED"
            )
            actual = _index(c, source["revision"])
            same_source = row["source"] == source["pin"]
        proofs = _diff(source.get("proofs"), actual["proofs"])
        pending = _diff(source.get("pending"), actual["pending"])
        ledger = actual["ledger"] == source["ledger"] and marker["source_revision"] == source["revision"]
        passed = same_source and ledger and not any((*proofs.values(), *pending.values()))
        report = dict(
            archive_id=marker["archive_id"],
            sha256=expect,
            matched=passed,
            at=hub.seconds(),
            same_source=same_source,
            ledger=ledger,
        )
        atomic(path, encode(report))
        return dict(**report, receipts=proofs, pending=pending)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="op", required=True)
    for name in ("inventory", "compare"):
        sub = actions.add_parser(name)
        sub.add_argument("--home", type=Path, required=True)
        if name == "inventory":
            sub.add_argument("--out", type=Path, required=True)
        else:
            sub.add_argument("--reference", type=Path, required=True)
            sub.add_argument("--expect", required=True)
    args = parser.parse_args()
    try:
        result = (
            inventory(args.home, args.out)
            if args.op == "inventory"
            else compare(args.home, args.reference, args.expect)
        )
        print(json.dumps(result))
        return 0 if result.get("matched", True) else 3
    except (Problem, ValueError, KeyError, TypeError, RuntimeError, OSError, sqlite3.Error) as error:
        print(json.dumps({"error": error.code if isinstance(error, Problem) else "DR_INVENTORY"}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

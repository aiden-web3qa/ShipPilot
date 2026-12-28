"""Bounded, real-time exercise on loopback. Always creates a disposable WH1 installation."""

import argparse
import json
import socket
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from uuid import uuid4

from pilot import dr_archive as backup
from pilot import dr_runtime as runtime
from pilot import net_hub as hub
from pilot import net_node as nodes
from pilot import net_wire as wire
from pilot.persist_archive import atomic, encode


def check(ok, code):
    if not ok:
        raise RuntimeError(code)


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait(check_fn, timeout=45):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = check_fn()
        if value:
            return value
        time.sleep(0.2)
    raise RuntimeError("Timed out waiting for simulated WH1 state")


@contextmanager
def listening(home):
    ready, stop = threading.Event(), threading.Event()
    errors = []

    def worker():
        try:
            runtime.run(home, stop, ready.set)
        except BaseException as exc:
            errors.append(exc)
            ready.set()

    task = threading.Thread(target=worker, name="WH1-exercise", daemon=True)
    task.start()
    try:
        check(ready.wait(60), "Listener readiness timeout")
        if errors:
            raise errors[0]
        wait(lambda: (runtime.health(home) or {}).get("ready"))
        yield
    finally:
        stop.set()
        task.join(40)
        check(not task.is_alive(), "Shutdown timeout")
    if errors:
        raise errors[0]
    check(runtime.health(home)["state"] == "STOPPED", "Unclean shutdown")


def enroll(root, home, station):
    invitation = root / (station + ".json")
    node = root / station
    hub.issue(home, station, invitation)
    wire.enroll(node, invitation)
    return node


def action(home, action, **fields):
    rev = hub.board(home)["revision"]
    return hub.board(home, "dr-supervisor", dict(id=uuid4().hex, revision=rev, action=action, **fields))


def cycle(home, node, label, buffered):
    with node.guard:
        name = node.status()["station"]
        action(home, "assign", station=name, parcel=label)
        check(node.sync()["job"]["parcel"] == label, "Job not leased")
        check(node.act("start")["pending"] == 1, "Missing start")
        if not buffered:
            node.sync()
        check(node.act("finish")["pending"] == (2 if buffered else 1), "Missing finish")
        state = node.sync()
        check(state["pending"] == 0 and not state["error"] and not state["job"], "Upload incomplete")
        with hub.transaction(home) as c:
            receipt = hub.verify(c, state["last_receipt"])
        check(receipt["parcel"] == label and receipt["station"] == name, "Mismatched receipt")
        return state["last_receipt"]


def exercise(root, out, seconds, period, interval):
    home, vault, key = root / "hub", root / "vault", root / "external.key"
    hub.initialize(home, port=port())
    backup.configure(home, vault, key, interval=interval, keep=3)
    proof = dict(
        simulated=True,
        field_signed=False,
        production_open=False,
        passed=False,
        duration_s=seconds,
        period_s=period,
        interval_s=interval,
        jobs=0,
        buffered=0,
        peak_ms=0,
        max_database_bytes=0,
        stations=dict.fromkeys(wire.STATIONS, 0),
        transport="HTTPS loopback",
        mode="wall-clock",
    )
    atomic(out / "progress.json", encode(proof))
    with listening(home), ExitStack() as stack, (out / "samples.jsonl").open("xb") as log:
        clients = []
        for name in wire.STATIONS:
            node = stack.enter_context(nodes.station(enroll(root, home, name)))
            stack.enter_context(node.running())
            node.sync()
            clients.append(node)
        start = time.monotonic()
        proof["start"] = hub.seconds()
        first = backup.status(home)["sequence"]
        receipts: set[str] = set()
        while True:
            before = time.monotonic()
            i = proof["jobs"]
            active = clients[i % 4]
            queued = i % 3 == 1
            result = cycle(home, active, f"SOAK-{i:07d}", queued)
            check(result not in receipts, "Duplicate receipt")
            receipts.add(result)
            proof["buffered"] += int(queued)
            proof["jobs"] += 1
            proof["stations"][wire.STATIONS[i % 4]] += 1
            elapsed = round((time.monotonic() - before) * 1000)
            board = hub.board(home)
            check(
                board["runtime"]["ready"] and not any(not a["closed"] for a in board["alerts"]),
                "Degraded runtime or unhandled alarm",
            )
            check(all(s["online"] and not s["pending"] for s in board["stations"]), "Station gap")
            check(all(not n.fatal for n in clients), "Lost heartbeat worker")
            status = backup.status(home)
            check(not status["failures"] and not status["warnings"], "Backup error")
            size = (home / hub.DB).stat().st_size
            proof.update(
                elapsed_s=round(time.monotonic() - start, 3),
                peak_ms=max(proof["peak_ms"], elapsed),
                max_database_bytes=max(proof["max_database_bytes"], size),
                automatic=status["sequence"],
            )
            log.write(
                encode(
                    dict(
                        at=hub.seconds(),
                        job=i,
                        receipt=result,
                        latency_ms=elapsed,
                        database_bytes=size,
                        backups=status["sequence"],
                        buffered=queued,
                    )
                )
                + b"\n"
            )
            log.flush()
            atomic(out / "progress.json", encode(proof))
            if time.monotonic() - start >= seconds and i >= 3:
                break
            time.sleep(
                max(0, min(period - (time.monotonic() - before), seconds - (time.monotonic() - start)))
            )
        check(backup.status(home)["sequence"] > first, "Scheduler did not create a new backup")
        check(all(not n.status()["pending"] for n in clients), "Queue not empty")
        proof.update(stop=hub.seconds(), pending=0, receipts=len(receipts))
    final = backup.backup(home)
    checked = backup.verify(vault / final["archive"], key)
    check(checked["receipts"] == len(receipts) and not checked["pending"], "Final snapshot mismatch")
    from pilot.persist_archive import hashfile

    reference = root / "vault-ledger" / (final["archive"] + ".json")
    check(hashfile(reference) == checked["ledger_sha256"], "Reconciliation ledger mismatch")
    proof.update(archived=checked["receipts"], ledger_verified=True, passed=True)
    atomic(out / "result.json", encode(proof))
    atomic(out / "progress.json", encode(proof))
    return proof


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--seconds", type=int, default=86400)
    parser.add_argument("--period", type=int, default=60)
    parser.add_argument("--interval", type=int, default=600)
    args = parser.parse_args()
    if not (
        30 <= args.seconds <= 604800
        and 1 <= args.period <= 600
        and 10 <= args.interval <= args.seconds // 2
    ):
        parser.error("Use 30..604800 s, cadence 1..600 s, and snapshot interval 10..min(86400,duration/2)")
    if args.interval > 86400:
        parser.error("Snapshot interval too long")
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="dr-soak-") as temp:
        print(json.dumps(exercise(Path(temp), out, args.seconds, args.period, args.interval)), flush=True)


if __name__ == "__main__":
    main()

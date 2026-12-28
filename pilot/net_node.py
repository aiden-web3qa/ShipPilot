"""Single-writer WH1 simulated station. Keep the exact request until the hub confirms it."""

import argparse
import json
import secrets
import sqlite3
import sys
import threading
import time
from contextlib import closing, contextmanager
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

from cryptography.exceptions import InvalidTag

from core.common import Problem, decode, digest, require
from pilot import persist_archive as archive
from pilot.fleet_model import PARCEL
from pilot.net_wire import enroll, exchange, hexkey, identity, private_path
from pilot.persist_service import locked

INTERVAL = 2
OFFLINE_LIMIT = 24 * 60 * 60
FAULTS = ("OK", "SCANNER", "CAMERA", "SCALE", "LOW_DISK")
ACTIONS = ("start", "finish", "release")


def clock():
    return int(time.time())


def _hold(state):
    if state["job"] and state["job"]["stage"] == "CAPTURING":
        state["job"]["stage"] = "HOLD"


def _event(state, op, at):
    job = state["job"]
    require(job and op in ACTIONS, 409, "NET_STAGE")
    require(at >= state["changed"], 409, "NET_CLOCK")
    sample = proof = None
    if op != "release":
        require(not state["blocked"], 409, "NET_BLOCKED")
        require(state["health"] == "OK", 409, "NET_DEVICE")
    if op == "start":
        require(job["stage"] == "LEASED", 409, "NET_STAGE")
        require(0 <= at - state["last"] < OFFLINE_LIMIT, 409, "NET_EXPIRED")
        job["stage"] = "CAPTURING"
    elif op == "finish":
        require(job["stage"] == "CAPTURING", 409, "NET_STAGE")
        # Deliberately synthetic metadata. This is neither a video nor a business receipt.
        sample = dict(
            format="net-sample/1",
            station=state["station"],
            device=state["device"],
            job=job["id"],
            parcel=job["parcel"],
            at=at,
            weight_g=1800,
            frames=60,
            simulated=True,
        )
        proof = dict(weight_g=sample["weight_g"], frames=sample["frames"], sha256=digest(sample))
        state["job"] = None
    else:
        state["job"] = None
    event = dict(id=uuid4().hex, job=job["id"], op=op, at=at, proof=proof)
    state["changed"] = at
    state["queue"].append(event["id"])
    return dict(event=event, sample=sample, parcel=job["parcel"])


def _reply(state, body, reply):
    """Check identity, sequence and the exact remote transition before acknowledging the local row."""
    keys = {"station", "device", "seq", "at", "ack", "job", "simulated"}
    if body["event"] and body["event"]["op"] == "finish":
        keys.add("receipt")
        require(isinstance(reply, dict) and hexkey(reply.get("receipt"), 32), 502, "NET_RESPONSE")
    require(
        isinstance(reply, dict)
        and set(reply) == keys
        and reply["device"] == state["device"]
        and reply["station"] == state["station"]
        and reply["simulated"] is True
        and type(reply["seq"]) is int
        and reply["seq"] == body["seq"] == state["seq"] + 1
        and type(reply["at"]) is int
        and reply["at"] > 0
        and reply["at"] >= state["server_at"]
        and reply["ack"] == (body["event"]["id"] if body["event"] else None),
        502,
        "NET_RESPONSE",
    )
    previous, job = state["remote"], reply["job"]
    event = body["event"]
    if event:
        require(previous and previous["id"] == event["job"], 502, "NET_RESPONSE")
        expected = previous | {"stage": "CAPTURING"} if event["op"] == "start" else None
        require(job == expected, 502, "NET_RESPONSE")
    elif previous:
        require(job == previous, 502, "NET_RESPONSE")
    elif job is not None:
        require(
            isinstance(job, dict)
            and set(job) == {"id", "parcel", "stage"}
            and job["stage"] == "LEASED"
            and hexkey(job["id"], 32)
            and isinstance(job["parcel"], str)
            and PARCEL.fullmatch(job["parcel"])
            and not body["pending"]
            and body["health"] == "OK",
            502,
            "NET_RESPONSE",
        )


class Node:
    """All writes use SQLite FULL. Only the short-lived journal transactions hold a database lock."""

    def __init__(self, home):
        self.home = home
        self.guard = threading.RLock()
        self.interrupted = threading.Event()
        self.fatal = False
        self.disconnected = False
        self.pair = identity(home)
        key = private_path(home / "node.key")
        self.file = private_path(home / "node.sqlite3")
        for suffix in ("-wal", "-shm", "-journal"):
            private_path(home / (self.file.name + suffix))
        fresh = not self.file.exists()
        require(fresh == (not key.exists()), 409, "NET_JOURNAL")
        if fresh:
            archive.atomic(key, secrets.token_bytes(32))
        require(key.stat().st_size == 32, 409, "NET_JOURNAL")
        self.key = key.read_bytes()
        with self._db() as db:
            if fresh:
                db.execute("create table node(id integer primary key check(id=1), payload blob not null)")
                db.execute("create table local_clip(ref text primary key, raw blob not null)")
                db.execute("create table journal(id text primary key, payload blob not null, ack blob)")
                self._save(
                    db,
                    dict(
                        **self.pair,
                        job=None,
                        remote=None,
                        health="OK",
                        seq=0,
                        changed=0,
                        last=0,
                        server_at=0,
                        error="",
                        blocked=False,
                        running=False,
                        last_ack=None,
                        last_receipt="",
                        queue=[],
                        flight=None,
                    ),
                )
            require(db.execute("pragma quick_check").fetchone() == ("ok",), 409, "NET_JOURNAL")
            state = self._state(db)
            if state["running"]:
                _hold(state)
                state["running"] = False
                self._save(db, state)

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(self.file, timeout=3)) as db:
            db.execute("pragma synchronous=FULL")
            with db:
                db.execute("begin immediate")
                yield db

    def _open(self, key, raw):
        try:
            return decode(archive.unseal(self.key, "node/1/" + key, raw))
        except (Problem, InvalidTag, ValueError, TypeError) as exc:
            raise Problem(409, "NET_JOURNAL") from exc

    def _seal(self, key, value):
        return archive.seal(self.key, "node/1/" + key, archive.encode(value))

    def _state(self, db):
        row = db.execute("select payload from node where id=1").fetchone()
        require(row, 409, "NET_JOURNAL")
        state = self._open("state", row[0])
        require(all(state[k] == v for k, v in self.pair.items()), 409, "NET_IDENTITY")
        return state

    def _save(self, db, state):
        db.execute("insert or replace into node values(1,?)", (self._seal("state", state),))

    def _view(self, state):
        exposed = ("station", "device", "job", "health", "seq", "last", "last_ack", "error", "blocked")
        return dict(
            **{k: state[k] for k in exposed},
            last_receipt=state.get("last_receipt", ""),
            pending=len(state["queue"]),
            disconnected=self.disconnected,
            simulated=True,
            production_open=False,
            field_signed=False,
        )

    def status(self):
        with self.guard, self._db() as db:
            return self._view(self._state(db))

    def act(self, op):
        with self.guard, self._db() as db:
            require(not self.fatal, 503, "NET_JOURNAL")
            state = self._state(db)
            item = _event(state, op, clock())
            key = item["event"]["id"]
            if op == "finish":
                from pilot.net_media import capture

                capture(db, self.key, item)
            db.execute("insert into journal values(?,?,null)", (key, self._seal("item/" + key, item)))
            self._save(db, state)
            return self._view(state)

    def device(self, health):
        require(health in FAULTS, 422, "NET_DEVICE")
        with self.guard, self._db() as db:
            state = self._state(db)
            state["health"] = health
            if health != "OK":
                _hold(state)
            self._save(db, state)
            return self._view(state)

    def _next(self, db, health):
        state = self._state(db)
        event = None
        if state["queue"]:
            key = state["queue"][0]
            row = db.execute("select payload from journal where id=? and ack is null", (key,)).fetchone()
            require(row, 409, "NET_JOURNAL")
            event = self._open("item/" + key, row[0])["event"]
            require(event["id"] == key, 409, "NET_JOURNAL")
        if state["flight"]:
            # An earlier heartbeat can still be in flight when an offline action is recorded.
            body = state["flight"]
            require(body["event"] is None or body["event"] == event, 409, "NET_JOURNAL")
            return body, True
        body = dict(
            seq=state["seq"] + 1,
            health=health or state["health"],
            pending=len(state["queue"]),
            event=event,
        )
        state["flight"] = body
        self._save(db, state)
        return body, False

    def _accept(self, db, body, reply, retry):
        state = self._state(db)
        require(state["flight"] == body, 409, "NET_JOURNAL")
        _reply(state, body, reply)
        event = body["event"]
        if event:
            key = state["queue"].pop(0)
            ack = dict(event, seq=reply["seq"], confirmed_at=reply["at"])
            if event["op"] == "finish":
                state["last_receipt"] = ack["receipt"] = reply["receipt"]
            changed = db.execute(
                "update journal set ack=? where id=? and ack is null",
                (self._seal("ack/" + key, ack), key),
            )
            require(changed.rowcount == 1, 409, "NET_JOURNAL")
            state["last_ack"] = ack
        # A reply can lag the local stage, e.g. finish was sealed while start was in flight.
        state.update(flight=None, seq=reply["seq"], remote=reply["job"], server_at=reply["at"])
        if not state["queue"] and (not state["job"] or state["job"]["stage"] != "HOLD"):
            state["job"] = deepcopy(reply["job"])
        # A replayed receipt is proof of delivery, not fresh authority to operate offline.
        if not retry:
            at = clock()
            if abs(at - reply["at"]) > 90 or at < state["changed"]:
                state.update(error="NET_CLOCK", blocked=True)
            else:
                state.update(last=min(at, reply["at"]), error="", blocked=False)
        self._save(db, state)
        return self._view(state)

    def sync(self, health=None):
        with self.guard:
            require(not self.fatal, 503, "NET_JOURNAL")
            require(not self.disconnected, 503, "NET_OFFLINE")
            try:
                # At most a pending heartbeat, start, finish/release, then the current health.
                for _ in range(4):
                    with self._db() as db:
                        body, retry = self._next(db, health)
                    require(identity(self.home) == self.pair, 409, "NET_IDENTITY")
                    reply = exchange(self.home, body)
                    with self._db() as db:
                        view = self._accept(db, body, reply, retry)
                    if not body["event"] and not retry:
                        require(not view["blocked"], 409, "NET_CLOCK")
                        return view
                raise Problem(409, "NET_JOURNAL")
            except Problem as exc:
                with self._db() as db:
                    state = self._state(db)
                    if exc.code != "NET_OFFLINE" or not state["blocked"]:
                        state["error"] = exc.code
                    if exc.code != "NET_OFFLINE":
                        state["blocked"] = True
                    if exc.code in ("NET_AUTH", "NET_IDENTITY"):
                        _hold(state)
                    self._save(db, state)
                raise

    def poll(self, health=None):
        try:
            return self.sync(health)
        except Problem:
            return self.status()

    def _heartbeat(self):
        try:
            while not self.interrupted.wait(INTERVAL):
                with self.guard:
                    if not self.disconnected:
                        self.poll()
        except Exception:
            self.fatal = True
            self.interrupted.set()

    @contextmanager
    def running(self):
        with self.guard, self._db() as db:
            state = self._state(db)
            state["running"] = True
            self._save(db, state)
        self.interrupted.clear()
        thread = threading.Thread(target=self._heartbeat, daemon=True, name="WH1-network")
        thread.start()
        try:
            yield
        finally:
            self.interrupted.set()
            thread.join()
            with self.guard, self._db() as db:
                state = self._state(db)
                _hold(state)
                state["running"] = False
                self._save(db, state)


@contextmanager
def station(home):
    private_path(home)
    require(home.is_dir(), 409, "NET_CONFIG")
    private_path(home / "identity.lock")
    with locked(home):
        yield Node(home)


def _print(view):
    print(json.dumps(view, ensure_ascii=False, separators=(",", ":")), flush=True)


def _interact(node):
    with node.running():
        _print(node.poll())
        while True:
            try:
                tokens = input().split()
            except EOFError:
                break
            if tokens == ["stop"]:
                break
            with node.guard:
                require(not node.fatal, 503, "NET_JOURNAL")
                try:
                    if tokens == ["status"]:
                        _print(node.status())
                        continue
                    if tokens == ["disconnect"]:
                        node.disconnected = True
                    elif tokens == ["connect"]:
                        node.disconnected = False
                    elif len(tokens) == 1 and tokens[0] in ACTIONS:
                        node.act(tokens[0])
                    elif len(tokens) == 2 and tokens[0] == "device":
                        node.device(tokens[1])
                    else:
                        raise Problem(422, "NET_COMMAND")
                    _print(node.status() if node.disconnected else node.poll())
                except Problem as exc:
                    _print(node.status() | {"error": exc.code})
    _print(node.status() if node.disconnected else node.poll("STOPPED"))


def main():
    parser = argparse.ArgumentParser(description="WH1 模拟联网工位。硬件与业务均为模拟，输出为 JSON。")
    parser.add_argument("action", choices=("enroll", "run", "once", "status", *ACTIONS))
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--bundle", type=Path, help="中央服务生成的本机专用邀请文件，仅注册时提供")
    args = parser.parse_args()
    try:
        require((args.action == "enroll") == bool(args.bundle), 422, "NET_BUNDLE")
        if args.action == "enroll":
            private_path(args.home / "identity.lock")
            enroll(args.home, args.bundle)
        with station(args.home) as node:
            try:
                if args.action == "run":
                    _interact(node)
                elif args.action == "once":
                    _print(node.sync())
                elif args.action in ACTIONS:
                    _print(node.act(args.action))
                else:
                    _print(node.status())
            except Problem as exc:
                _print(node.status() | {"error": exc.code})
                return 2
        return 0
    except KeyboardInterrupt:
        return 1
    except Problem as exc:
        _print({"error": exc.code})
    except (OSError, RuntimeError, sqlite3.Error, ValueError, KeyError):
        _print({"error": "NET_LOCAL"})
    return 2


if __name__ == "__main__":
    sys.exit(main())

"""Local durable capture queue. Never repeat a physical action after process death."""

import json
import re
import sqlite3
import threading
import time
from uuid import uuid4

from core.common import Problem, digest, now, require, utc
from pilot import chain_work as work
from pilot.net_wire import private_path

CAPTURE = ("CAPTURING", "WAITING", "INSPECTING")
BAD = ("BLOCKED", "INTERRUPTED")
PARCEL = re.compile("[A-Z0-9][A-Z0-9-]{5,39}")
ATTEMPT = re.compile("[0-9a-f]{32}")
COMMAND = re.compile("[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
ACTIONS = {
    "inventory": set(),
    "capture": {"parcel", "mode"},
    "inspect": {"attempt", "condition", "note", "ice_present", "other_present"},
    "approve": {"attempt", "condition", "note"},
    "confirm": {"attempt", "prompt_id"},
    "cancel": {"attempt"},
    "archive": {"attempt"},
    "reject": {"attempt"},
    "retry": {"attempt"},
    "verify": {"attempt"},
}


def valid(expression, value):
    return isinstance(value, str) and expression.fullmatch(value) is not None


def validate(data):
    op = data.get("action")
    require(
        type(op) is str
        and op in ACTIONS
        and set(data) == ACTIONS[op] | {"action", "station", "command_id"}
        and valid(COMMAND, data["command_id"]),
        422,
        "CHAIN_INPUT",
    )
    if op == "inventory":
        return op
    if op == "capture":
        require(valid(PARCEL, data["parcel"]), 422, "CHAIN_PARCEL")
        require(data["mode"] in ("SIMULATED", "HARDWARE"), 422, "CHAIN_INPUT")
    else:
        require(valid(ATTEMPT, data["attempt"]), 422, "CHAIN_INPUT")
    if op == "inspect":
        require(
            data["station"] == "RC-02"
            and type(data["ice_present"]) is bool
            and type(data["other_present"]) is bool,
            422,
            "CHAIN_INPUT",
        )
    if op in ("inspect", "approve"):
        cond, note = data["condition"], data["note"]
        if data["station"] == "RC-02":
            require(
                cond in ("INTACT", "DAMAGED", "SHORT", "WRONG", "UNCERTAIN")
                and isinstance(note, str)
                and len(note) <= 160
                and note.isprintable()
                and (cond == "INTACT" or note.strip()),
                422,
                "CHAIN_INPUT",
            )
        else:
            require(cond == note == "", 422, "CHAIN_INPUT")
    return op


def enabled(repo, station):
    from pilot.fleet import writable

    return writable(repo, now()) and station not in repo.data.get("switching", {}).get("paused", ())


def reason(exc):
    code = exc.code if isinstance(exc, Problem) else str(exc)
    return code if re.fullmatch("[A-Z0-9_]{2,64}", code) else "CHAIN_VERIFY"


class Queue:
    def __init__(self, repo):
        self.repo = repo
        self.root = private_path(repo.home / "chain")
        self.root.mkdir(exist_ok=True)
        self.node = getattr(repo, "node_home", None)
        self.home = repo.network_home or (self.root / "central")
        self.dest = "TLS" if self.node else "HUB" if repo.network_home else "LOCAL"
        self.route = self.dest + "/" + str(self.node or self.home)
        self.lock = threading.Condition()
        self.active = None
        self.inventory = {}
        self.cancel = threading.Event()
        self.stopped = False
        self.db = sqlite3.connect(private_path(self.root / "queue.sqlite3"), check_same_thread=False)
        try:
            self.db.executescript("""
                PRAGMA synchronous=FULL;
                CREATE TABLE IF NOT EXISTS job (
                    id TEXT PRIMARY KEY, route TEXT, station TEXT, parcel TEXT,
                    state TEXT, doc TEXT, UNIQUE(route,station,parcel));
                CREATE INDEX IF NOT EXISTS station_state ON job(route,station,state);
                CREATE TABLE IF NOT EXISTS command(id TEXT PRIMARY KEY, hash TEXT);
                CREATE TABLE IF NOT EXISTS history(
                    id INTEGER PRIMARY KEY, at TEXT, attempt TEXT, actor TEXT, action TEXT, state TEXT, detail TEXT);
            """)
            with self.db:
                for (doc,) in self.db.execute(
                    "SELECT doc FROM job WHERE state IN ('CAPTURING','INSPECTING','WAITING')"
                ).fetchall():
                    row = json.loads(doc)
                    self.transition(row, "restart", state="INTERRUPTED", issue="INTERRUPTED")
            if self.dest == "LOCAL":
                from pilot import net_hub

                if not self.home.exists():
                    net_hub.initialize(self.home)
                else:
                    net_hub.profile(self.home)
            self.sender = threading.Thread(target=self.send_loop, name="ship-originals", daemon=True)
            self.sender.start()
        except BaseException:
            self.db.close()
            raise

    def close(self):
        with self.lock:
            self.stopped = True
            self.cancel.set()
            worker = self.active
            self.lock.notify_all()
        if worker:
            worker.join()
        self.sender.join()
        self.db.close()

    def get(self, station, attempt):
        data = self.db.execute(
            "SELECT doc FROM job WHERE route=? AND station=? AND id=?", (self.route, station, attempt)
        ).fetchone()
        require(data, 404, "CHAIN_NOT_FOUND")
        return json.loads(data[0])

    def rows(self, station, parcel=None):
        with self.lock:
            rows = self.db.execute(
                """SELECT doc FROM job WHERE route=? AND station=? AND (? IS NULL OR parcel=?)
                ORDER BY state NOT IN ('SYNCED','ARCHIVED') DESC, rowid DESC LIMIT 100""",
                (self.route, station, parcel, parcel),
            ).fetchall()
            return [{k: v for k, v in json.loads(d).items() if k not in ("pin", "due")} for (d,) in rows]

    def transition(self, row, action, actor="", **changes):
        row.update(prompt="", prompt_id="", at=utc(now()))
        row.update(changes)
        self.db.execute(
            "UPDATE job SET doc=?, state=? WHERE id=?", (json.dumps(row), row["state"], row["attempt"])
        )
        self.db.execute(
            "INSERT INTO history VALUES (NULL,?,?,?,?,?,?)",
            (row["at"], row["attempt"], actor, action, row["state"], row["issue"]),
        )

    def scan(self, station, actor):
        try:
            result = work.inventory(self.root, station)
        except Exception:
            result = dict(
                at=utc(now()),
                serial=None,
                cameras=None,
                matched=False,
                acquired=False,
                issues=["DEVICE_IO"],
            )
        with self.lock:
            self.inventory[station] = result
            self.active = None
            self.lock.notify_all()
            with self.db:
                self.db.execute(
                    "INSERT INTO history VALUES (NULL,?,?,?,?,?,?)",
                    (result["at"], "", actor, "inventory", station, json.dumps(result)),
                )

    def command(self, actor, data):
        op = validate(data)
        station = data["station"]
        require((station == "central") == (op == "verify"), 403, "CHAIN_DENIED")
        key = data["command_id"]
        hashed = digest([actor, self.route, data])
        if op != "cancel":
            require(enabled(self.repo, station), 409, "CHAIN_BUSY")
        with self.lock:
            old = self.db.execute("SELECT hash FROM command WHERE id=?", (key,)).fetchone()
            if old:
                require(old[0] == hashed, 409, "CHAIN_STALE")
                return
            require(not self.stopped, 409, "CHAIN_BUSY")
            if op == "verify":
                from pilot import unified_hub

                try:
                    result = unified_hub.verify(self.home, data["attempt"])
                    require(result["verified"], 409, "CHAIN_VERIFY")
                except Exception as exc:
                    raise Problem(409, "CHAIN_VERIFY") from exc
                with self.db:
                    self.db.execute("INSERT INTO command VALUES (?,?)", (key, hashed))
                    self.db.execute(
                        "INSERT INTO history VALUES (NULL,?,?,?,?,?,?)",
                        (utc(now()), data["attempt"], actor, op, "SYNCED", ""),
                    )
                return
            if op in ("inventory", "capture", "inspect"):
                require(self.active is None, 409, "CHAIN_BUSY")
            if op == "inventory":
                with self.db:
                    self.db.execute("INSERT INTO command VALUES (?,?)", (key, hashed))
                self.inventory[station] = dict(scanning=True)
                self.active = threading.Thread(
                    target=self.scan, args=(station, actor), daemon=True, name="chain-inventory"
                )
                self.active.start()
                return
            with self.db:
                self.db.execute("INSERT INTO command VALUES (?,?)", (key, hashed))
                if op == "capture":
                    if data["mode"] == "HARDWARE":
                        require(work.configured(self.root, station), 409, "CHAIN_CONFIG")
                    row = dict(
                        station=station,
                        parcel=data["parcel"],
                        actor=actor,
                        mode=data["mode"],
                        attempt=uuid4().hex,
                        issue="",
                        receipt="",
                        net_g=None,
                        files=[],
                        digest="",
                        weights=None,
                        condition="",
                        note="",
                        verified_at="",
                        approved_by="",
                    )
                    try:
                        self.db.execute(
                            "INSERT INTO job VALUES (?,?,?,?,?,?)",
                            (row["attempt"], self.route, station, row["parcel"], "NEW", ""),
                        )
                    except sqlite3.IntegrityError as exc:
                        raise Problem(409, "CHAIN_DUPLICATE") from exc
                    self.transition(row, op, actor, state="CAPTURING")
                else:
                    row = self.get(station, data["attempt"])
                    state = row["state"]
                    changes = {}
                    if op == "inspect":
                        require(state == "CAPTURED", 409, "CHAIN_STALE")
                        changes = {
                            k: data[k] for k in ("condition", "note", "ice_present", "other_present")
                        }
                        changes["state"] = "INSPECTING"
                    elif op == "approve":
                        require(state == "REVIEW", 409, "CHAIN_STALE")
                        changes = dict(
                            state="PENDING",
                            approved_by=actor,
                            due=0,
                            condition=data["condition"],
                            note=data["note"],
                        )
                    elif op == "retry":
                        require(state == "PENDING", 409, "CHAIN_STALE")
                        changes = dict(due=0, issue="")
                    elif op == "reject":
                        require(state in ("CAPTURED", "REVIEW"), 409, "CHAIN_STALE")
                        changes = dict(state="ARCHIVED", issue="MANUAL_HOLD")
                    elif op == "archive":
                        require(state in BAD, 409, "CHAIN_STALE")
                        changes = dict(state="ARCHIVED")
                    elif op == "confirm":
                        require(
                            state == "WAITING" and row["prompt_id"] == data["prompt_id"], 409, "CHAIN_STALE"
                        )
                        changes = dict(state=row["resume"])
                    elif op == "cancel":
                        require(state in CAPTURE, 409, "CHAIN_STALE")
                        changes = dict(state="INTERRUPTED", issue="CANCELLED")
                    self.transition(row, op, actor, **changes)
            if op == "cancel":
                self.cancel.set()
            if op in ("capture", "inspect"):
                self.cancel.clear()
                self.active = threading.Thread(
                    target=self.run, args=(op, row), daemon=True, name="ship-" + station
                )
                self.active.start()
            self.lock.notify_all()

    def prompt(self, row, message):
        with self.lock:
            if self.cancel.is_set():
                return False
            with self.db:
                self.transition(
                    row,
                    "prompt",
                    resume=row["state"],
                    state="WAITING",
                    prompt=message.replace("回车", "点击确认"),
                    prompt_id=uuid4().hex,
                )

            def answered():
                return (
                    self.cancel.is_set() or self.get(row["station"], row["attempt"])["state"] != "WAITING"
                )

            if not self.lock.wait_for(answered, timeout=150):
                raise ValueError("PROMPT_TIMEOUT")
            row["state"] = row["resume"]
            return not self.cancel.is_set()

    def run(self, op, row):
        try:
            fn = work.capture if op == "capture" else work.inspect
            outcome = fn(self.root, row, lambda text: self.prompt(row, text), self.cancel.is_set)
        except Exception as exc:
            outcome = dict(state="BLOCKED", issue=reason(exc))
        with self.lock:
            try:
                if self.cancel.is_set():
                    # A cancellation may already have been acknowledged and archived.
                    if self.get(row["station"], row["attempt"])["state"] not in CAPTURE:
                        return
                    outcome = dict(state="INTERRUPTED", issue="CANCELLED")
                with self.db:
                    self.transition(row, op + "-end", **outcome)
            finally:
                self.active = None
                self.lock.notify_all()

    def send_loop(self):
        while True:
            with self.lock:
                if self.stopped:
                    return
                rows = self.db.execute(
                    "SELECT doc FROM job WHERE state='PENDING' AND route=? ORDER BY rowid", (self.route,)
                ).fetchall()
                row = next(
                    (
                        r
                        for r in map(lambda x: json.loads(x[0]), rows)
                        if r["due"] <= time.time() and enabled(self.repo, r["station"])
                    ),
                    None,
                )
                if not row:
                    self.lock.wait(timeout=3)
                    continue
            try:
                changes = work.seal(self.root, row, self.home, self.node)
                changes["issue"] = ""
            except Exception as exc:
                code = reason(exc)
                blocked = (
                    isinstance(exc, (ValueError, FileNotFoundError))
                    or code.startswith("ORIGINAL_")
                    or code in {"CHAIN_MEDIA", "CHAIN_VERIFY", "NET_DIRECTORY", "CHAIN_CONFLICT"}
                )
                changes = dict(state="BLOCKED" if blocked else "PENDING", issue=code, due=time.time() + 45)
            with self.lock, self.db:
                self.transition(row, "upload", **changes)
                self.lock.notify_all()

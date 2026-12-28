"""Local pilot actions. No production release flag, external submission or site signature."""

import json
import threading
from base64 import b64encode
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import Request

from core.common import Problem, digest, require
from core.evidence.register import uuid_text
from edge.runtime import transaction
from phase3.access import scope
from pilot import desk, gate
from pilot.verify_report import envelope

FIELDS = {
    "ARM": {"limit"},
    "CHECK": {"group", "scenario"},
    "REQUEST": set(),
    "APPROVE": set(),
    "STOP": set(),
    "VIEW": {"participant"},
    "ANSWER": {"participant", "token", "topic", "delta", "basis"},
}
STAFF = ("SUPERVISOR",)


def validate(b):
    op = b.get("action")
    require(isinstance(op, str) and op in FIELDS, 422, "ACTION")
    keys = {"action", "revision", "station"} | FIELDS[op]
    require(
        set(b) == keys
        or (op == "CHECK" and set(b) == keys | {"options"})
        or (op == "STOP" and set(b) == keys | {"batch"} and isinstance(b["batch"], str)),
        422,
        "FIELDS",
    )
    require(type(b["revision"]) is int and 0 <= b["revision"] < 2**53, 422, "REVISION")
    require(isinstance(b["station"], str) and b["station"] in gate.OWNERS, 422, "STATION")
    if op in ("ANSWER", "VIEW"):
        require(type(b["participant"]) is int and 1 <= b["participant"] <= 10, 422, "PARTICIPANT")
    if op == "ANSWER":
        require(isinstance(b["token"], str) and len(b["token"]) == 36, 422, "TOKEN")
        require(
            b["topic"] in ("WEIGHT", "DAMAGE", "OTHER")
            and b["basis"] in ("NET", "GROSS", "UNKNOWN")
            and type(b["delta"]) is int
            and 0 <= b["delta"] <= 99999,
            422,
            "RESPONSE",
        )
    try:
        return digest(b)
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise Problem(422, "INPUT") from exc


def trial(c, b, actor):
    station, number = b["station"], b["participant"]
    row = c.execute(
        "select * from pilot_reader where station=? and participant=?", (station, number)
    ).fetchone()
    t = gate.ticks()
    if b["action"] == "VIEW":
        require(not row or (not row["answer"] and t - row["started"] >= 120000), 409, "USED_TRIAL")
        token = str(uuid4())
        c.execute(
            "insert or replace into pilot_reader values(?,?,?,?,?,null)", (station, number, actor, token, t)
        )
        return dict(participant=number, token=token, started=t)
    require(
        row and not row["answer"] and row["token"] == b["token"] and row["actor"] == actor,
        409,
        "WRONG_TRIAL",
    )
    elapsed = t - row["started"]
    require(elapsed >= 5000, 409, "STILL_VISIBLE")
    require(elapsed < 120000, 409, "TRIAL_EXPIRED")
    answer = {k: b[k] for k in ("participant", "topic", "delta", "basis")}
    answer["elapsed_ms"] = elapsed
    c.execute("update pilot_reader set answer=? where token=?", (gate.encode(answer), row["token"]))
    return dict(correct=desk.score(answer), field_signed=False, elapsed_ms=elapsed, participant=number)


def replay(c, actor, idem, fp):
    row = c.execute("select * from pilot_replay where actor=? and idem=?", (actor, idem)).fetchone()
    if row:
        require(row["fp"] == fp, 409, "KEY_REUSED")
        return json.loads(row["response"])
    return None


def dispatch(env, request, b, fp, results=None):
    op = b["action"]
    reader = op in ("VIEW", "ANSWER")
    with (
        env.pilot_switch_lock,
        scope(env, request, ("REVIEWER",) if reader else STAFF, write=op != "STOP") as (_, x, idem),
        transaction(env.edge) as c,
    ):
        if op == "STOP":
            # A safety stop remains available to the scoped supervisor while shop
            # writes are disabled. Retain the same idempotency contract as a write.
            idem = uuid_text(request.headers.get("idempotency-key", ""))
        else:
            require(not env.pilot_paused, 503, "GATE_CLOSED")
        previous = replay(c, x.actor, idem, fp)
        if previous is not None:
            require(op != "VIEW", 409, "USED_TRIAL")
            return previous
        st = gate.read(c, b["station"])
        if op == "STOP" and "batch" in b:
            require(st["batch"] == b["batch"] and st["revision"] >= b["revision"], 409, "STALE_REVISION")
        else:
            target = b["revision"] + int(op == "CHECK" and results is not None)
            require(reader or st["revision"] == target, 409, "STALE_REVISION")
        if op in ("ARM", "REQUEST", "APPROVE", "CHECK"):
            env.supervisor.shift_guard(c, b["station"])
        if op == "CHECK" and results is None:
            require(st["mode"] not in ("PENDING", "LIMITED"), 409, "STOP_FIRST")
            gate.begin_check(c, st, b, x.actor)
            return None
        if reader:
            data = trial(c, b, x.actor)
        else:
            data = gate.transition(env, c, st, b, x.actor, results)
        c.execute("insert into pilot_replay values(?,?,?,?)", (x.actor, idem, fp, gate.encode(data)))
        if op == "VIEW":
            data.pop("started")
            data["image"] = "data:image/png;base64," + b64encode(desk.checked("preview")).decode()
        return data


def switch_shop(env, version, enable, reason, actor="lab-operator"):
    from ops.gates import switch

    # Serialize with both approval and edge scans. Local changes roll back on
    # stale shop versions. If the final SQLite commit fails after PostgreSQL
    # has stopped the shop, the independent admission interlock stays closed.
    with env.pilot_switch_lock, env.local.lock:
        with transaction(env.edge) as c:
            from pilot import rig

            for station in gate.OWNERS:
                if not enable:
                    rig.stop(c, station, "lab-operator", "SHOP_PAUSED")
                st = gate.read(c, station)
                if st["mode"] == "STOPPED":
                    if enable and env.pilot_paused:
                        last = gate.journal(c, st)[-1]
                        if last["actor"] == "lab-operator" and (last["info"] or {}).get("resume_training"):
                            st["mode"] = "TRAINING"
                            gate.record(c, st, "lab-operator", "TRAINING", dict(reason="SHOP_REOPENED"))
                elif not enable or (env.pilot_paused and st["mode"] != "TRAINING"):
                    info = dict(reason="SHOP_PAUSED", resume_training=st["mode"] == "TRAINING")
                    st.update(mode="STOPPED", expires_ms=None)
                    gate.record(c, st, "lab-operator", "STOP", info)
            revision = switch(env.owner, "DEMO", "SHOP-A", version, enable, reason, actor)
            if not enable:
                env.pilot_paused = True
        env.pilot_paused = not enable
        return revision


def install(env):
    from lab import floor
    from pilot import appeal_api, case_desk, endurance_api, handoff, management, rig_api, shift_api

    gate.install(env)
    env.pilot_switch_lock = threading.Lock()
    env.pilot_paused = False
    key = env.durable_key("pilot") if getattr(env, "persistent", False) else Ed25519PrivateKey.generate()
    lock = threading.Lock()

    shift_api.install(env, key)
    rig_api.install(env, key)
    endurance_api.install(env, key)
    appeal_api.install(env, key)
    floor.install(env)
    case_desk.install(env)
    handoff.install(env)
    management.install(env)
    if getattr(env, "persistent", False):
        from pilot.persist_edge import activate

        activate(env)

    @env.app.get("/pilot/state")
    def state(request: Request, station: str):
        with scope(env, request, STAFF), transaction(env.edge) as c:
            return gate.view(c, gate.read(c, station))

    @env.app.get("/pilot/report")
    def report(request: Request, station: str):
        with scope(env, request, STAFF), transaction(env.edge) as c:
            st = gate.read(c, station)
            return envelope(key, st, gate.journal(c, st), gate.view(c, st))

    @env.app.post("/pilot/actions")
    def act(request: Request, b: dict):
        fp = validate(b)
        if b["action"] != "CHECK":
            return dispatch(env, request, b, fp)
        # Do not hold a station or database transaction during a codec/queue experiment.
        with lock:
            data = dispatch(env, request, b, fp)
            if data is not None:
                return data
            try:
                results = gate.run_checks(b["station"], b)
            except (OSError, ValueError, RuntimeError) as exc:
                raise Problem(409, "RECHECK_REQUIRED") from exc
            return dispatch(env, request, b, fp, results)

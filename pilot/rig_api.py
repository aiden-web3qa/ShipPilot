"""Allow only known simulations. File/transport selection is never exposed over HTTP."""

import json
import threading

from fastapi import Request

from core.common import Problem, digest, require
from core.evidence.register import uuid_text
from edge.runtime import transaction
from phase3.access import scope
from pilot import gate, rig, watch
from pilot.verify_report import sign

FIELDS = {
    "ARM": {"channels"},
    "CHECK": {"group", "scenario"},
    "REQUEST": set(),
    "APPROVE": set(),
    "STOP": {"batch"},
}
STAFF = ("SUPERVISOR",)


def validate(b):
    op = b.get("action")
    require(isinstance(op, str) and op in FIELDS, 422, "ACTION")
    require(set(b) == {"action", "station", "revision"} | FIELDS[op], 422, "FIELDS")
    require(type(b["revision"]) is int and 0 <= b["revision"] < 2**53, 422, "REVISION")
    require(isinstance(b["station"], str) and b["station"] in gate.OWNERS, 422, "STATION")
    if op == "ARM":
        require(type(b["channels"]) is int and b["channels"] in rig.CHANNELS, 422, "CHANNELS")
    if op == "CHECK":
        g, scenario = b["group"], b["scenario"]
        require(
            isinstance(g, str)
            and g in rig.SCENARIOS
            and isinstance(scenario, str)
            and scenario in rig.SCENARIOS[g],
            422,
            "BAD_SCENARIO",
        )
    if op == "STOP":
        require(isinstance(b["batch"], str) and 1 <= len(b["batch"]) <= 64, 422, "BATCH")
    return digest(b)


def run(station, channels, group, scenario):
    from pilot import rig_io, rig_video

    return (
        rig_io.check(station, scenario) if group == "io" else rig_video.check(station, channels, scenario)
    )


def dispatch(env, request, b, fp, result=None):
    stop = b["action"] == "STOP"
    with (
        env.pilot_switch_lock,
        scope(env, request, STAFF, write=not stop) as (_, x, idem),
        transaction(env.edge) as c,
    ):
        require(x.actor in watch.CREW, 403, "RIG_SCOPE")
        if stop:
            idem = uuid_text(request.headers.get("idempotency-key", ""))
        else:
            require(not env.pilot_paused, 503, "GATE_CLOSED")
        prior = c.execute(
            "select fp,response from rig_request where actor=? and idem=?", (x.actor, idem)
        ).fetchone()
        if prior:
            require(prior[0] == fp, 409, "KEY_REUSED")
            return json.loads(prior[1])
        st, events = rig.load(c, b["station"])
        if stop:
            require(st["batch"] == b["batch"] and st["revision"] >= b["revision"], 409, "STALE_REVISION")
        else:
            require(st["revision"] == b["revision"] + int(result is not None), 409, "STALE_REVISION")
        trial = rig.transition(env, c, st, events, b, x.actor, result)
        if trial:
            return trial
        data = rig.view(env, c, st, events)
        c.execute("insert into rig_request values(?,?,?,?)", (x.actor, idem, fp, gate.encode(data)))
        return data


def install(env, key):
    rig.install(env)
    trial_lock = threading.Lock()

    @env.app.get("/rig/state")
    def state(request: Request, station: str):
        with scope(env, request, STAFF), transaction(env.edge) as c:
            return rig.view(env, c, *rig.load(c, station))

    @env.app.get("/rig/report")
    def report(request: Request, station: str):
        with scope(env, request, STAFF), transaction(env.edge) as c:
            doc = rig.export(env, c, station)
            rig.validate_export(doc)
            return sign(key, doc)

    @env.app.post("/rig/actions")
    def command(request: Request, b: dict):
        fp = validate(b)
        if b["action"] != "CHECK":
            return dispatch(env, request, b, fp)
        # Bound the machine to one benchmark. Stops and inspections never take this lock.
        with trial_lock:
            trial = dispatch(env, request, b, fp)
            if not isinstance(trial, tuple):
                return trial
            try:
                result = run(*trial)
            except (OSError, RuntimeError, ValueError) as exc:
                raise Problem(409, "RECHECK_REQUIRED") from exc
            return dispatch(env, request, b, fp, result)

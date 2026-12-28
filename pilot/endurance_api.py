"""Rehearse outside the admission lock, compare snapshots and commit with shift changes."""

import json
import threading

from fastapi import Request

from core.common import digest, require
from core.evidence.register import uuid_text
from edge.runtime import transaction
from phase3.access import scope
from pilot import endurance as lab
from pilot import endurance_ledger, endurance_model, endurance_samples, gate, watch
from pilot.verify_report import sign

FIELDS = {
    "MODEL": {"scenario", "options"},
    "SAMPLES": {"scenario"},
    "LEDGER": set(),
    "ALERT": {"shift_revision"},
}
STAFF = ("SUPERVISOR",)


def validate(b):
    op = b.get("action")
    require(isinstance(op, str) and op in FIELDS, 422, "ACTION")
    require(set(b) == {"action", "station", "revision"} | FIELDS[op], 422, "FIELDS")
    require(isinstance(b["station"], str) and b["station"] in gate.OWNERS, 422, "STATION")
    for k in ("revision", "shift_revision"):
        if k in b:
            require(type(b[k]) is int and 0 <= b[k] < 2**53, 422, "REVISION")
    if "scenario" in b:
        require(
            isinstance(b["scenario"], str) and b["scenario"] in lab.SCENARIOS[op.lower()],
            422,
            "BAD_SCENARIO",
        )
    if op == "MODEL":
        opts = b["options"]
        limits = endurance_model.LIMITS
        require(
            isinstance(opts, dict)
            and opts.keys() == limits.keys()
            and all(type(opts[k]) is int and lo <= opts[k] <= hi for k, (lo, hi) in limits.items()),
            422,
            "OPTIONS",
        )
    return digest(b)


def dispatch(env, request, b, fp, result=None):
    # Pausing the shop must not prevent diagnosis or a request to hold the station.
    with env.pilot_switch_lock, scope(env, request, STAFF) as (_, x, _), transaction(env.edge) as c:
        require(x.actor in watch.CREW, 403, "ENDURANCE_SCOPE")
        idem = uuid_text(request.headers.get("idempotency-key", ""))
        prior = c.execute(
            "select fp,response from endurance_request where actor=? and idem=?", (x.actor, idem)
        ).fetchone()
        if prior:
            require(prior[0] == fp, 409, "KEY_REUSED")
            return json.loads(prior[1])
        site = b["station"]
        if b["action"] != "ALERT" and result is None:
            require(lab.load(c, site)[0]["revision"] == b["revision"], 409, "STALE_REVISION")
            return (endurance_ledger.capture(env, c, site) if b["action"] == "LEDGER" else None,)
        data = lab.save(env, c, b, x.actor, result)
        c.execute("insert into endurance_request values(?,?,?,?)", (x.actor, idem, fp, gate.encode(data)))
        return data


def install(env, key):
    lab.install(env)
    lock = threading.Lock()

    @env.app.get("/endurance/state")
    def state(request: Request, station: str):
        with scope(env, request, STAFF), transaction(env.edge) as c:
            return lab.view(env, c, station)

    @env.app.get("/endurance/report")
    def report(request: Request, station: str):
        with scope(env, request, STAFF), transaction(env.edge) as c:
            doc = lab.export(c, station)
            lab.validate_export(doc)
            return sign(key, doc)

    @env.app.post("/endurance/actions")
    def command(request: Request, b: dict):
        fp = validate(b)
        if b["action"] == "ALERT":
            return dispatch(env, request, b, fp)
        with lock:
            trial = dispatch(env, request, b, fp)
            if not isinstance(trial, tuple):
                return trial
            if b["action"] == "LEDGER":
                result = endurance_ledger.run(env, trial[0])
            elif b["action"] == "MODEL":
                result = endurance_model.run(b["station"], b["scenario"], b["options"])
            else:
                result = endurance_samples.run(b["station"], b["scenario"])
            return dispatch(env, request, b, fp, result)

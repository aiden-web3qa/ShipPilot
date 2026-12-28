"""Scoped, station-specific shift commands; device trials run outside write locks."""

import json
from pathlib import Path

from fastapi import Request

from core.common import Problem, digest, now, require, utc
from core.evidence.register import uuid_text
from edge.runtime import transaction
from phase3.access import scope
from pilot import gate, watch
from pilot.verify_report import sign

STAFF = ("SUPERVISOR",)
FIELDS = {
    "ALERT": {"kind"},
    "CLAIM": set(),
    "CHECK": {"scenario"},
    "RESUME": set(),
    "HANDOVER": set(),
    "ACCEPT": set(),
    "CANCEL": set(),
}
ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "docs/evidence-shift/chain.json"


def load_archive():
    from pilot.shift_chain import verify

    try:
        report = json.loads(ARCHIVE.read_bytes())
        pin = json.loads((ROOT / "contracts/shift.json").read_bytes())["archive_sha256"]
        require(report["sha256"] == pin, 409, "ARCHIVE_CHANGED")
        verify(report)
        return report
    except (ValueError, TypeError, AttributeError, KeyError, IndexError, OSError) as exc:
        raise Problem(409, "ARCHIVE_CHANGED") from exc


def validate(b):
    op = b.get("action")
    require(isinstance(op, str) and op in FIELDS, 422, "ACTION")
    require(set(b) == {"action", "station", "revision"} | FIELDS[op], 422, "FIELDS")
    require(isinstance(b["station"], str) and b["station"] in gate.OWNERS, 422, "STATION")
    require(type(b["revision"]) is int and 0 <= b["revision"] < 2**53, 422, "REVISION")
    for k in FIELDS[op]:
        require(isinstance(b[k], str) and len(b[k]) <= 40, 422, "FIELDS")
    return digest(b)


def dispatch(env, request, b, fp, result=None):
    write = b["action"] != "ALERT"
    with (
        env.pilot_switch_lock,
        scope(env, request, STAFF, write=write) as (_, x, idem),
        transaction(env.edge) as c,
    ):
        require(
            x.actor == request.state.principal["username"]
            if hasattr(env, "accounts")
            else x.actor in watch.CREW,
            403,
            "SHIFT_OWNER",
        )
        if not write:
            idem = uuid_text(request.headers.get("idempotency-key", ""))
        else:
            require(not env.pilot_paused, 503, "GATE_CLOSED")
        prior = c.execute(
            "select fp,response from shift_command where actor=? and idem=?", (x.actor, idem)
        ).fetchone()
        if prior:
            require(prior[0] == fp, 409, "KEY_REUSED")
            return json.loads(prior[1])
        st, events = watch.load(c, b["station"])
        require(st["revision"] == b["revision"] + int(result is not None), 409, "STALE_REVISION")
        kind = watch.transition(env, c, st, events, b, x.actor, result)
        if kind:
            return kind
        data = watch.view(env, c, st, events)
        c.execute("insert into shift_command values(?,?,?,?)", (x.actor, idem, fp, gate.encode(data)))
        return data


def install(env, key):
    watch.install(env)

    @env.app.get("/shift/state")
    def state(request: Request, station: str):
        with scope(env, request, STAFF), transaction(env.edge) as c:
            return watch.view(env, c, *watch.load(c, station))

    @env.app.get("/shift/report")
    def report(request: Request, station: str):
        with scope(env, request, STAFF), transaction(env.edge) as c:
            st, events = watch.load(c, station)
            return sign(
                key,
                dict(
                    format="shift-rehearsal/1",
                    simulated=True,
                    production_open=False,
                    field_signed=False,
                    scope=gate.SCOPE,
                    at=utc(now()),
                    state=st,
                    events=events,
                    snapshot=watch.snapshot(env, c, station),
                    boot=env.boot,
                    config=env.local.config_hash,
                ),
            )

    @env.app.get("/shift/chain")
    def archive(request: Request):
        with scope(env, request, STAFF):
            return load_archive()

    @env.app.post("/shift/actions")
    def command(request: Request, b: dict):
        if hasattr(env, "accounts") and b.get("action") == "HANDOVER" and "recipient" in b:
            validate({k: v for k, v in b.items() if k != "recipient"})
            require(isinstance(b["recipient"], str), 422, "FIELDS")
            fp = digest(b)
        else:
            fp = validate(b)
        response = dispatch(env, request, b, fp)
        if not isinstance(response, str):
            return response
        try:
            result = watch.run(b["station"], response, b["scenario"])
        except (OSError, ValueError, RuntimeError) as exc:
            raise Problem(409, "RECHECK_REQUIRED") from exc
        return dispatch(env, request, b, fp, result)

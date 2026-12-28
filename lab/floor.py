"""Receiver projection and exceptional stop for local workstations."""

import json
from uuid import uuid4

from fastapi import Request

from core import cases
from core.common import Problem, now, require, utc
from core.evidence.register import can_see, record
from core.identity import station_auth
from core.uow import Context
from edge.runtime import bump, event, load, transaction
from phase3.access import scope

RC = "RC-02"


def summary(row):
    return dict(
        return_id=row["return_id"],
        order_id=row["order_id"],
        version=row["version"],
        status=row["status"],
        tails=[item[-4:] for item in row["expected_tracking"]],
    )


def lots(c, actor, row):
    for e in cases.material(c, row):
        manifest = e["manifest"]
        if e["station_id"] != RC or manifest["purpose"] != "RETURN":
            continue
        try:
            can_see(c, actor, dict(e, order_id=row["order_id"]))
        except Problem as exc:
            if exc.status == 404:
                continue
            raise
        custody = c.execute(
            """select slot, hand_off_id from custody where local_ticket_id=%s
               and station_id=%s and (evidence_id is null or evidence_id=%s)""",
            (e["local_ticket_id"], RC, e["evidence_id"]),
        ).fetchone()
        history = [
            dict(
                revision=h["input_version"],
                at=utc(h["created_at"]),
                notes=h["body"]["condition_notes"],
                scope=h["body"]["scope"],
            )
            for h in c.execute(
                """select input_version,created_at,body from inspection
                   where intake_id=%s and return_id=%s and evidence_id=%s
                   order by input_version desc""",
                (e["intake_id"], row["return_id"], e["evidence_id"]),
            )
        ]
        weight = manifest["weight"]
        yield dict(
            id=str(e["evidence_id"]),
            ticket=e["local_ticket_id"],
            custody=custody,
            mapping=e["mapping_version"],
            intake=str(e["intake_id"]) if e["intake_id"] else None,
            gross=weight["gross_weight_g"],
            net=weight["net_weight_g"],
            weight=weight["weight_version"],
            assets=[i["asset_id"] for i in manifest["assets"]],
            integrity=e["integrity"],
            bound=e["binding_status"] == "BOUND",
            missing=e["missing_items"],
            history=history,
        )


def verify_operator(env, username, data):
    """Receipts and inspections must refer to this receiver's immutable recording."""
    eid = data.get("evidence_id")
    require(isinstance(eid, str), 422, "BAD_UUID")
    actor = Context("DEMO", username, str(uuid4()), RC)
    with env.app.state.db.transaction("DEMO") as c:
        evidence = record(c, eid)
        require(
            evidence["station_id"] == RC and evidence["manifest"]["purpose"] == "RETURN", 404, "NOT_VISIBLE"
        )
        can_see(c, actor, evidence, write=True)


def supervisor(env, request, station):
    require(hasattr(env, "accounts"), 404, "NOT_VISIBLE")
    principal = getattr(request.state, "principal", None)
    if not principal or "manage" not in principal["permissions"]:
        raise Problem(403, "SUPERVISOR_REQUIRED")
    require(isinstance(station, str) and station in env.supervisor.checks, 404, "UNKNOWN_STATION")
    return principal["username"]


def occupied(c, station):
    state = c.execute(
        "select revision from station_state where tenant='DEMO' and station=?", (station,)
    ).fetchone()
    current = c.execute(
        """select session_id from local_session where tenant='DEMO' and station=?
           and state in ('STARTING','RECORDING','CLOSING')""",
        (station,),
    ).fetchone()
    active = None
    if current:
        row, d = load(c, current[0])
        active = dict(
            session_id=current[0],
            operator=d["actor"],
            state=row["state"],
            started=d.get("recorded_at"),
            tail=(d["scan"].get("scan_value") or "")[-4:],
        )
    pending = c.execute(
        "select count(*) from scan_inbox where tenant='DEMO' and station=? and state='WAITING'", (station,)
    ).fetchone()[0]
    return dict(station=station, revision=state[0] if state else 0, active=active, pending=pending)


def install(env):
    @env.app.get("/floor/handover")
    def handover(request: Request, station: str):
        supervisor(env, request, station)
        with transaction(env.edge) as c:
            return occupied(c, station)

    @env.app.post("/floor/handover")
    def interrupt(request: Request, data: dict):
        station = data.get("station")
        actor = supervisor(env, request, station)
        require(
            set(data) == {"station", "session_id", "reason", "revision"} and type(data["revision"]) is int,
            422,
            "FIELDS",
        )
        reason = data["reason"]
        require(
            isinstance(reason, str) and 4 <= len(reason.strip()) <= 300 and reason.isprintable(),
            422,
            "REASON",
        )
        sid = data["session_id"]
        with env.local.lock:
            with transaction(env.edge) as c:
                snapshot = occupied(c, station)
                active = snapshot["active"]
                require(
                    snapshot["revision"] == data["revision"]
                    and sid == (active["session_id"] if active else None),
                    409,
                    "STALE_REVISION",
                )
                require(active or snapshot["pending"], 409, "NOT_OCCUPIED")
                require(not active or active["state"] != "CLOSING", 409, "SEAL_IN_PROGRESS")
                detail = dict(
                    kind="SUPERVISOR_STOP",
                    session_id=sid,
                    supervisor=actor,
                    operator=active["operator"] if active else None,
                    reason=reason.strip(),
                    cancelled=snapshot["pending"],
                )
                incident = str(uuid4())
                c.execute(
                    "insert into incident values(?,?,?,?,?)",
                    (incident, station, actor, utc(now()), json.dumps([detail])),
                )
                # Preserve queue rows and actor attribution. Never issue a replacement
                # ticket or resume old media under the supervisor's identity.
                c.execute(
                    """update scan_inbox set state='CANCELLED',
                             payload=json_set(payload,'$.incident',?)
                             where tenant='DEMO' and station=? and state='WAITING'""",
                    (incident, station),
                )
                if active:
                    row, d = load(c, sid)
                    event(
                        c,
                        row,
                        "HANDOVER",
                        dict(detail, ticket=d["scan"]["local_ticket_id"], incident=incident),
                    )
                    event(c, row, "ABORTED", dict(detail, incident=incident))
                    bump(c, row, "ABORTED")
                else:
                    c.execute(
                        "update station_state set revision=revision+1 where tenant='DEMO' and station=?",
                        (station,),
                    )
            gate = env.local.gates.get(("DEMO", station))
            if gate:
                gate.revoked = True
        if sid:
            env.supervisor.stop(sid)
        return dict(station=station, state="ABORTED" if sid else "CLEARED", cancelled=snapshot["pending"])

    @env.app.get("/floor/returns")
    def incoming(request: Request, rid: str = "", after: str = "", eid: str = ""):
        with scope(env, request, ("RECEIVER",)) as (c, actor, _):
            station_auth(c, actor, {"station_id": RC})
            require(RC not in env.supervisor.offline, 409, "STATION_OFFLINE")
            if eid:
                evidence = record(c, eid)
                can_see(c, actor, evidence)
                require(
                    evidence["station_id"] == RC
                    and evidence["binding_status"] == "BOUND"
                    and evidence["return_id"],
                    404,
                    "NOT_VISIBLE",
                )
                rid = evidence["return_id"]
            if rid:
                row = cases.case(c, rid, ["SHOP-A"], lock=False)
                require(row["kind"] == "RETURN_REFUND", 404, "NOT_VISIBLE")
                return {**summary(row), "lots": list(lots(c, actor, row))}
            rows = c.execute(
                """select return_id, order_id, version, status, expected_tracking from return_case
                   where shop_id='SHOP-A' and kind='RETURN_REFUND' and return_id>%s
                   order by return_id limit 51""",
                (after,),
            ).fetchall()
            return dict(
                items=[summary(r) for r in rows[:50]],
                next=rows[49]["return_id"] if len(rows) > 50 else None,
            )

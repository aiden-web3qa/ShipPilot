from datetime import datetime
from uuid import uuid4

from core import cases
from core.common import digest, now, require
from core.evidence.register import record
from core.rules.evaluate import evaluate
from core.uow import Effect


def save(c, x, b, station, ev=None):
    ticket = b["local_ticket_id"]
    require(datetime.fromisoformat(b["arrival_at"]) <= now(), 422, "ARRIVAL_TIME")
    require(ticket != b["parent_ticket"], 409, "PARENT_TICKET")
    if b["evidence_id"]:
        ev = ev or record(c, b["evidence_id"], True)
        require(
            ev["station_id"] == station
            and ev["manifest"]["purpose"] == "RETURN"
            and ev["local_ticket_id"] == ticket,
            409,
            "CUSTODY_EVIDENCE",
        )
        if ev["return_id"]:
            cases.case(c, ev["return_id"], cases.shops(c, x, ["RECEIVER"]), False)
    if b["parent_ticket"]:
        parent = c.execute(
            "select * from custody where local_ticket_id=%s for update", (b["parent_ticket"],)
        ).fetchone()
        require(
            parent
            and parent["station_id"] == station
            and parent["state"] in ("HELD", "SPLIT")
            and not parent["parent_ticket"],
            409,
            "INVALID_PARENT",
        )
        c.execute("update custody set state='SPLIT' where local_ticket_id=%s", (b["parent_ticket"],))
    c.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))", ("box:" + ticket,))
    old = c.execute("select * from custody where local_ticket_id=%s for update", (ticket,)).fetchone()
    if old:
        require(
            all(old[k] == b[k] for k in ("slot", "hand_off_id", "station_id", "parent_ticket"))
            and old["arrival_at"] == datetime.fromisoformat(b["arrival_at"])
            and (not old["evidence_id"] or str(old["evidence_id"]) == b["evidence_id"]),
            409,
            "TICKET_USED",
        )
        if not old["evidence_id"] and ev:
            c.execute(
                "update custody set evidence_id=%s where local_ticket_id=%s", (ev["evidence_id"], ticket)
            )
        return old["state"]
    state = "HELD"
    if (
        ev
        and ev["return_id"]
        and cases.case(c, ev["return_id"], lock=False)["status"] in ("CANCELLED", "CLOSED")
    ):
        state = "REVIEW"
    row = c.execute(
        """insert into custody(tenant_id,local_ticket_id,hand_off_id,station_id,slot,state,arrival_at,parent_ticket,evidence_id,recorded_by)
        values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict do nothing returning local_ticket_id""",
        (
            x.tenant,
            ticket,
            b["hand_off_id"],
            station,
            b["slot"],
            state,
            b["arrival_at"],
            b["parent_ticket"],
            b["evidence_id"],
            x.actor,
        ),
    ).fetchone()
    require(row, 409, "OBJECT_ASSIGNED")
    return state


def custody(c, x, b, st):
    t = b["local_ticket_id"]
    state = save(c, x, b, st["station_id"])
    work = c.execute(
        "select task_id from assignment where local_ticket_id=%s and state='OPEN' order by task_id limit 1",
        (t,),
    ).fetchone()
    task = str(work["task_id"]) if work else None
    if state in ("HELD", "REVIEW") and not task:
        task = cases.notify(
            c, x, None, "取消后到货，请核实处置" if state == "REVIEW" else "保管待交接", t, st["station_id"]
        )
    return Effect(dict(local_ticket_id=t, state=state, work_id=task), "CUSTODY", t, 1, "CUSTODY")


def receive(c, x, b, st):
    rid = b["_target"]
    ticket = b["local_ticket_id"]
    ev = record(c, b["evidence_id"], True)
    r = cases.case(c, rid, cases.shops(c, x, ["RECEIVER"]))
    require(
        r["kind"] == "RETURN_REFUND"
        and ev["return_id"] == rid
        and ev["station_id"] == st["station_id"]
        and ev["binding_status"] == "BOUND"
        and ev["mapping_version"] == b["mapping_version"]
        and ev["local_ticket_id"] == ticket
        and ev["manifest"]["purpose"] == "RETURN",
        409,
        "INTAKE_TARGET",
    )
    old = c.execute(
        "select * from intake where (local_ticket_id=%s or evidence_id=%s) and voided_at is null",
        (ticket, b["evidence_id"]),
    ).fetchone()

    def ack(i, v):
        return dict(
            intake_id=str(i),
            case_version=v,
            return_id=rid,
            local_ticket_id=ticket,
            received_at=b["received_at"],
        )

    if old:
        require(old["request_hash"] == digest(b), 409, "INTAKE_CONFLICT")
        return Effect(ack(old["intake_id"], b["case_version"] + 1), "REPLAY_INTAKE", rid, r["version"])
    cases.current(r, b)
    require(r["status"] in ("WAIT_RETURN", "IN_REVIEW", "NEED_INFO"), 409, "DISPOSITION_REQUIRED")
    scan = ev["manifest"]["scan_value"]
    require(
        not scan or scan in r["expected_tracking"] or ev["mapping_version"] > 1, 409, "TRACKING_CHANGED"
    )
    require(datetime.fromisoformat(b["received_at"]) <= now(), 422, "RECEIPT_TIME")
    held = c.execute("select * from custody where local_ticket_id=%s for update", (ticket,)).fetchone()
    if held:
        require(
            held["state"] in ("HELD", "REVIEW")
            and held["station_id"] == st["station_id"]
            and held["slot"] == b["storage_slot"]
            and held["hand_off_id"] == b["hand_off_id"]
            and held["arrival_at"] <= datetime.fromisoformat(b["received_at"])
            and (not held["evidence_id"] or str(held["evidence_id"]) == b["evidence_id"]),
            409,
            "CUSTODY_MISMATCH",
        )
    else:
        save(
            c,
            x,
            dict(
                station_id=st["station_id"],
                local_ticket_id=ticket,
                arrival_at=b["received_at"],
                parent_ticket=None,
                evidence_id=b["evidence_id"],
                slot=b["storage_slot"],
                hand_off_id=b["hand_off_id"],
            ),
            st["station_id"],
            ev,
        )
    c.execute(
        "update custody set state='ASSIGNED',evidence_id=%s where local_ticket_id=%s",
        (b["evidence_id"], ticket),
    )
    iid = uuid4()
    added = c.execute(
        "insert into intake values(%s,%s,%s,%s,%s,%s,%s,null,%s) on conflict do nothing",
        (x.tenant, iid, rid, ticket, b["evidence_id"], b["mapping_version"], b["received_at"], digest(b)),
    )
    require(added.rowcount, 409, "INTAKE_CONFLICT")
    c.execute(
        "update assignment set state='DONE',version=version+1 where local_ticket_id=%s and state='OPEN' and reason in ('保管待交接','改绑后重新交接')",
        (ticket,),
    )
    # Receiving another parcel invalidates a prior count shortage.
    c.execute(
        "update case_fact set valid=false,void_at=clock_timestamp() where return_id=%s and code='C01' and void_at is null",
        (rid,),
    )
    r = evaluate(c, cases.move(c, r, "IN_REVIEW"))
    return cases.event(ack(iid, r["version"]), "INTAKE_RECEIVED", r)

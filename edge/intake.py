"""Durable custody first. Reconnect only after the evidence registration has a server id."""

import json
from uuid import uuid4

from core.common import now, require, utc, validate
from edge.runtime import bump, event, store, transaction


def capture(db, ticket, slot, batch, parent=None):
    ticket = ticket or "BOX-" + str(uuid4())
    with transaction(db) as c:
        existing = c.execute("select body from custody_outbox where ticket=?", (ticket,)).fetchone()
        if existing:
            row = json.loads(existing[0])
            require(
                (row["slot"], row["hand_off_id"], row["parent_ticket"]) == (slot, batch, parent),
                409,
                "TICKET_USED",
            )
        else:
            save(c, ticket, slot, batch, parent)
    return ticket


def save(c, ticket, slot, batch, parent=None):
    data = dict(
        local_ticket_id=ticket,
        station_id="RC-02",
        arrival_at=utc(now()),
        slot=slot,
        hand_off_id=batch,
        parent_ticket=parent,
        evidence_id=None,
    )
    validate("recordCustodyBody", data)
    require(
        not c.execute("select 1 from custody_outbox where ticket=?", (ticket,)).fetchone(),
        409,
        "TICKET_USED",
    )
    c.execute(
        "insert into custody_outbox values(?,?,?,?,null)", (ticket, "RC-02", json.dumps(data), str(uuid4()))
    )
    return data


def mark(c, row, d, action, b):
    require(
        row["station"] == "RC-02" and row["state"] == "RECORDING" and not d["gaps"] and not d["issues"],
        409,
        "NOT_RECORDING",
    )
    if action == "outside":
        require(not d.get("outside") and not d.get("opened"), 409, "ALREADY_RECORDED")
        d["outside"] = save(c, d["scan"]["local_ticket_id"], b.get("slot"), b.get("hand_off_id"))
        event(c, row, "OUTSIDE", d["outside"])
    elif action == "unpack":
        require(d.get("outside") and d.get("weight") and not d.get("opened"), 409, "BEFORE_OPEN_REQUIRED")
        d["opened"] = utc(now())
        event(c, row, "RETURN_OPEN", dict(locked_mg=d["gross"], actor=d["actor"]))
    else:
        require(d.get("opened") and d.get("ref") and not d.get("checked_parts"), 409, "WEIGH_FIRST")
        from edge.scale.service import payload

        w = payload(c, row, d)
        parts = [w[k] for k in ("packaging_g", "ice_g", "other_tare_g")]
        require(all(p is not None for p in parts) and w["net_weight_g"] is not None, 409, "INCOMPLETE_TARE")
        # Synthetic independent component readings, never used to overwrite the frozen lock.
        goods = b.get("goods_g")
        require(type(goods) is int and 0 <= goods <= 30000, 422, "BAD_PRODUCT_WEIGHT")
        data = dict(
            weight_version=w["weight_version"],
            goods_g=goods,
            components_g=parts,
            source="SIMULATED",
            actor=d["actor"],
            matched=goods == w["net_weight_g"],
        )
        d["checked_parts"] = data
        event(c, row, "UNPACK_COMPONENTS", data)
    bump(c, row, "RECORDING")
    store(c, row, d)
    return dict(ok=True)


def enqueue(db, ticket, rid, receipt, inspection):
    require(rid and not any(ch in rid for ch in "/?#"), 422, "RETURN_ID")
    with transaction(db) as c:
        held = c.execute("select body from custody_outbox where ticket=?", (ticket,)).fetchone()
        require(held, 409, "NEED_CUSTODY")
        info = json.loads(held[0])
        ack = dict(
            receipt,
            local_ticket_id=ticket,
            received_at=utc(now()),
            storage_slot=info["slot"],
            hand_off_id=info["hand_off_id"],
        )
        for kind, data in [("receipts", ack), ("inspections", inspection)]:
            c.execute(
                "insert into unpack_queue(ticket,kind,body,operation_key) values(?,?,?,?)",
                (ticket, "returns/" + rid + "/" + kind, json.dumps(data), str(uuid4())),
            )


def flush(db, ticket, send, *, custody_only=False):
    with transaction(db) as c:
        held = c.execute("select * from custody_outbox where ticket=?", (ticket,)).fetchone()
        require(held, 409, "MISSING_TICKET")
    if not held["result"]:
        result = send("custody", json.loads(held["body"]), held["recorded"])
        with transaction(db) as c:
            c.execute("update custody_outbox set result=? where ticket=?", (json.dumps(result), ticket))
    if custody_only:
        return None
    previous: dict = {}
    with transaction(db) as c:
        rows = c.execute("select * from unpack_queue where ticket=? order by seq", (ticket,)).fetchall()
    for row in rows:
        if row["result"]:
            previous = json.loads(row["result"])
            continue
        data = json.loads(row["body"])
        if row["kind"].endswith("/inspections"):
            require(previous and previous.get("intake_id"), 409, "MISSING_RECEIPT")
            data.update(case_version=previous["case_version"], intake_id=previous["intake_id"])
        previous = send(row["kind"], data, row["operation_key"])
        with transaction(db) as c:
            c.execute("update unpack_queue set result=? where seq=?", (json.dumps(previous), row["seq"]))
    return previous

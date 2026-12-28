from datetime import datetime

from psycopg.types.json import Jsonb

from core import cases
from core.common import digest, now, require
from core.returns import quota
from core.uow import Effect


def record(c, x, b, rights):
    rid = b["_target"]
    src = b["source"]
    ref = b["reference"]
    code = b["outcome_code"]
    r = cases.case(c, rid, rights)
    if src == "PLATFORM":
        require(
            c.execute(
                "select 1 from return_source where actor_id=%s and shop_id=%s and platform=%s and allow_result",
                (x.actor, r["shop_id"], r["platform"]),
            ).fetchone(),
            403,
            "SOURCE",
        )
    else:
        require(code in ("NO_REFUND", "CLOSE"), 403, "INTERNAL_CLOSE_ONLY")
    require(datetime.fromisoformat(b["occurred_at"]) <= now(), 422, "FUTURE_RESULT")
    require(code in ("FULFILLED", "PARTIAL", "NO_REFUND", "CLOSE", "REFUNDED"), 422, "UNKNOWN_OUTCOME")
    c.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))", (digest([src, ref]),))
    old = c.execute(
        "select * from outcome_inbox where source=%s and reference=%s for update", (src, ref)
    ).fetchone()
    current_round = r["round_no"] == b["round_no"] and r["status"] not in ("CANCELLED", "CLOSED")
    if old:
        require(
            old["return_id"] == rid
            and all(old["payload"][k] == b[k] for k in ("outcome_code", "round_no", "occurred_at")),
            409,
            "RESULT_CONFLICT",
        )
        if old["state"] != "PENDING" or old["payload"]["case_version"] == b["case_version"]:
            return Effect(cases.detail(c, r), "OUTCOME_REPLAY", rid, r["version"])
    else:
        if current_round:
            # Only a matching existing receipt can resume a pending allocation.
            quota.require_no_pending_outcome(c, rid)
        c.execute(
            "insert into outcome_inbox(tenant_id,source,reference,return_id,round_no,payload,state) values(%s,%s,%s,%s,%s,%s,'PENDING')",
            (x.tenant, src, ref, rid, b["round_no"], Jsonb(b)),
        )

    def state(value):
        c.execute("update outcome_inbox set state=%s where source=%s and reference=%s", (value, src, ref))

    if not current_round:
        state("REVIEW")
        cases.notify(c, x, r, "非当前轮次或已办结，核实结果")
        return cases.event(cases.detail(c, r), "OUTCOME_REVIEW", r)
    cases.current(r, b)
    if src == "AUTHORIZED_INTERNAL":
        require(r["status"] == "DECIDED", 409, "NO_DECISION")
    rows = c.execute(
        "select * from return_line where return_id=%s order by package_line_id for update", (rid,)
    ).fetchall()
    amounts = {}
    if code in ("PARTIAL", "FULFILLED", "REFUNDED"):
        # Quantities are positive integers. A partial receipt must leave at least
        # one unit unconsumed, otherwise no later allocation could ever match.
        reserved = sum(a["reserved"] for a in rows)
        require(reserved >= (2 if code == "PARTIAL" else 1), 409, "ALLOCATION_CONFLICT")
        fact = c.execute(
            """select body from case_fact where return_id=%s and code='ALLOCATION' and source_ref=%s and valid and confirmed_by is not null""",
            (rid, ref),
        ).fetchone()
        if not fact:
            if old:
                return Effect(cases.detail(c, r), "OUTCOME_REPLAY", rid, r["version"])
            cases.notify(c, x, r, quota.ALLOCATION_WORK)
            return cases.event(cases.detail(c, r), "AWAIT_ALLOCATION", r)
        amounts = quota.aggregate(fact["body"]["lines"])
        require(
            sum(amounts.values()) > 0 and ((code == "PARTIAL") == (sum(amounts.values()) < reserved)),
            409,
            "ALLOCATION_CONFLICT",
        )
    ids = [line["package_line_id"] for line in rows]
    quota.lock(c, r["order_id"], ids, False)
    for line in rows:
        lid = line["package_line_id"]
        n = line["reserved"]
        used = amounts.get(lid, 0)
        require(0 <= used <= n, 409, "AMOUNT_CHANGED")
        c.execute(
            "update return_line set reserved=0,consumed=consumed+%s,released=released+%s where return_id=%s and package_line_id=%s",
            (used, n - used, rid, lid),
        )
        c.execute(
            "update parcel_line set reserved=reserved-%s,consumed=consumed+%s where package_line_id=%s",
            (n, used, lid),
        )
    quota.audit(c, r["order_id"], ids)
    state("APPLIED")
    fresh = cases.move(c, r, "CLOSED")
    cases.log_action(
        c, x, fresh, "OUTCOME", dict(b, allocation=amounts), digest([src, ref]), r["latest_eval_id"]
    )
    c.execute(
        "update assignment set state='DONE',version=version+1 where return_id=%s and state='OPEN' and local_ticket_id is null",
        (rid,),
    )
    # Older installations could accept multiple pending receipts for the same
    # round. Keep each competing result visible without applying its quantity.
    others = c.execute(
        """update outcome_inbox set state='REVIEW'
           where return_id=%s and round_no=%s and source='PLATFORM' and state='PENDING'
           returning reference""",
        (rid, r["round_no"]),
    ).fetchall()
    for other in others:
        cases.notify(c, x, fresh, "同轮其他平台回执待复核 · " + other["reference"])
    return cases.event(cases.detail(c, fresh), "OUTCOME_APPLIED", fresh)

from datetime import datetime

from psycopg.types.json import Jsonb

from core.common import digest, require, utc
from core.identity import scopes
from core.returns import quota
from core.uow import Effect


def allowed(c, ctx, req):
    rights = scopes(c, ctx, ["ORDER_SOURCE"])
    if "action" in req:
        target = c.execute("select * from return_case where return_id=%s", (req["return_id"],)).fetchone()
        require(target and any(x["shop_id"] == target["shop_id"] for x in rights), 404, "NOT_VISIBLE")
    else:
        target = req
    require(any(x["shop_id"] == target["shop_id"] for x in rights), 403, "SHOP_DENIED")
    row = c.execute(
        "select source,allow_result from return_source where actor_id=%s and platform=%s and shop_id=%s",
        (ctx.actor, target["platform"], target["shop_id"]),
    ).fetchone()
    require(row and ("action" not in req or row["allow_result"]), 403, "RETURN_SOURCE_DENIED")
    return "RETURN:" + row["source"]


def shape(case, brief=False):
    result = {k: case[k] for k in ("return_id", "version", "round_no", "status")}
    deadline = case["deadline_at"]
    result.update(
        deadline_at=utc(deadline) if deadline else None, missing_items=[] if deadline else ["DEADLINE"]
    )
    if brief:
        tip = {"CLOSED": "已办结", "CANCELLED": "已撤销"}.get(case["status"])
        if not tip:
            tip = ("立即核实截止时间。" if not deadline else "") + (
                "无退件，按申请材料审核" if case["kind"] == "REFUND_ONLY" else "等待退件，核对运单"
            )
        tip = {
            "NEED_INFO": "等待补证",
            "DECIDED": "等待外部结果",
            "IN_REVIEW": "核对交接和检查记录" if case["kind"] != "REFUND_ONLY" else tip,
        }.get(case["status"], tip)
        from core.common import now

        if (
            deadline
            and case["status"] not in ("CLOSED", "CANCELLED")
            and (deadline - now()).total_seconds() < 7200
        ):
            tip = ("已超期，" if deadline <= now() else "临近截止，") + tip
        result["next_action"] = tip
    else:
        result.update(order_id=case["order_id"], latest_eval=None, inspection_ids=[], active_receipts=[])
    return result


def apply(c, ctx, b, src):
    rid = b["return_id"]
    ev = b["event_id"]
    action = b.get("action", "OPEN")
    c.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))", (digest([ctx.tenant, src, ev]),))
    previous = c.execute("select * from source_event where source=%s and event_id=%s", (src, ev)).fetchone()
    if previous:
        require(previous["digest"] == digest(b), 409, "EVENT_CONTENT_CHANGED")
        old = previous["payload"]["result"]
        return Effect(old, "RETURN_REPLAY", rid, old["version"])
    changed = True
    if action == "OPEN":
        case = open_case(c, ctx, b)
    else:
        case, changed = settle(c, b, src)
    from core import cases

    if action == "OPEN":
        from core.rules.evaluate import evaluate

        case = evaluate(c, case)
        if not case["deadline_at"]:
            cases.notify(c, ctx, case, "核实截止时间")
    elif changed:
        cases.finish_work(c, ctx, case)
        c.execute("update return_case set latest_eval_id=null where return_id=%s", (rid,))
        case["latest_eval_id"] = None
    result = cases.detail(c, case)
    c.execute(
        """insert into source_event(tenant_id,source,event_id,digest,result_ref,status,payload)
     values (%s,%s,%s,%s,%s,%s,%s)""",
        (ctx.tenant, src, ev, digest(b), rid, action, Jsonb({"request": b, "result": result})),
    )
    if not changed:
        # Retain the new source event for conflict checks, without replaying consequences.
        return Effect(result, "RETURN_REPLAY", rid, case["version"])
    return Effect(
        result,
        "RETURN_" + action,
        rid,
        case["version"],
        "RETURN_" + action,
        {"event": ev, "status": case["status"]},
        {"shop_id": case["shop_id"]},
    )


def open_case(c, ctx, b):
    oid = b["order_id"]
    rid = b["return_id"]
    nums = b["expected_tracking"]
    require(not any(ch in rid for ch in "/?#") and rid not in (".", ".."), 422, "BAD_ID")
    require(
        all(n.strip() and len(n) <= 256 and chr(0) not in n for n in nums) and len(set(nums)) == len(nums),
        422,
        "BAD_TRACKING",
    )
    require(b["kind"] != "REFUND_ONLY" or not nums, 422, "REFUND_HAS_PARCEL")
    if b["deadline_at"]:
        require(
            datetime.fromisoformat(b["deadline_at"]) >= datetime.fromisoformat(b["occurred_at"]),
            422,
            "BAD_DEADLINE",
        )
    lines = quota.aggregate(b["lines"])
    row = c.execute(
        "select 1 from sale_order where order_id=%s and shop_id=%s and platform=%s for share",
        (oid, b["shop_id"], b["platform"]),
    ).fetchone()
    require(row, 404, "ORDER_NOT_VISIBLE")
    quota.lock(c, oid, lines)
    case = c.execute(
        """insert into return_case(tenant_id,return_id,platform,shop_id,external_return_no,order_id,kind,status,expected_tracking,reason_code,deadline_at)
      values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict do nothing returning *""",
        (
            ctx.tenant,
            rid,
            b["platform"],
            b["shop_id"],
            b["external_return_no"],
            oid,
            b["kind"],
            "WAIT_RETURN" if b["kind"] == "RETURN_REFUND" else "IN_REVIEW",
            Jsonb(nums),
            b["reason_code"],
            b["deadline_at"],
        ),
    ).fetchone()
    require(case, 409, "RETURN_CONFLICT")
    quota.reserve(c, ctx.tenant, oid, rid, lines)
    return case


def settle(c, b, src):
    rid = b["return_id"]
    a = b["action"]
    case = c.execute("select * from return_case where return_id=%s for update", (rid,)).fetchone()
    require(case, 404, "NOT_VISIBLE")
    if a == "CANCEL" and case["status"] == "CANCELLED":
        require(b["reference"] is None, 409, "TERMINAL")
        return case, False
    require(case["version"] == b["expected_version"], 409, "STALE_VERSION")
    if a == "COMPENSATE":
        event = c.execute(
            "select 1 from source_event where source=%s and event_id=%s and result_ref=%s and status='FULFILL'",
            (src, b["reference"], rid),
        ).fetchone()
        require(case["status"] == "CLOSED" and event, 409, "INVALID_COMPENSATION")
    else:
        allowed = (
            ("IN_REVIEW", "WAIT_RETURN", "NEED_INFO") if a == "CANCEL" else ("IN_REVIEW", "WAIT_RETURN")
        )
        require(case["status"] in allowed and b["reference"] is None, 409, "TERMINAL")
    quota.transfer(c, case, a)
    updated = c.execute(
        "update return_case set status=%s,version=version+1 where return_id=%s returning *",
        ("CLOSED" if a == "FULFILL" else "CANCELLED", rid),
    ).fetchone()
    return updated, True


def read(c, ctx, params, rid):
    shops = sorted({x["shop_id"] for x in scopes(c, ctx, ["REVIEWER", "SUPERVISOR"])})
    if rid is not None:
        case = c.execute(
            "select * from return_case where return_id=%s and shop_id=any(%s)", (rid, shops)
        ).fetchone()
        require(case, 404, "NOT_VISIBLE")
        from core.cases import detail

        return detail(c, case)
    from core import feed

    return feed.read(c, ctx, params)

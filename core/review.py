from datetime import datetime
from uuid import uuid4

from psycopg.types.json import Jsonb

from core import cases
from core.common import now, require, utc
from core.returns import quota
from core.rules.evaluate import evaluate
from core.uow import Effect


def visible_task(c, x, tid, rights):
    row = c.execute(
        """select a.* from assignment a left join return_case r using(tenant_id,return_id)
        where task_id=%s and (r.shop_id=any(%s) or (a.return_id is null and exists
        (select 1 from custody u join station s using(tenant_id,station_id) join role_scope v using(tenant_id,warehouse_id)
          where u.local_ticket_id=a.local_ticket_id and v.actor_id=%s and role_code='SUPERVISOR' and v.revoked_at is null and v.expires_at>clock_timestamp()))) for update of a""",
        (tid, rights, x.actor),
    ).fetchone()
    require(row, 404, "NOT_VISIBLE")
    return row


def work(c, x, b):
    rights = cases.shops(c, x)

    def rows():
        items = []
        for row in c.execute(
            """select a.* from assignment a left join return_case r using(tenant_id,return_id)
        where a.state=%s and (r.shop_id=any(%s) or (a.return_id is null and exists
        (select 1 from custody u join station s using(tenant_id,station_id) join role_scope v using(tenant_id,warehouse_id)
          where u.local_ticket_id=a.local_ticket_id and v.actor_id=%s and role_code='SUPERVISOR' and v.revoked_at is null and v.expires_at>clock_timestamp())))
        order by a.due_at,a.task_id""",
            (b["state"], rights, x.actor),
        ):
            items.append(
                dict(
                    task_id=str(row["task_id"]),
                    return_id=row["return_id"],
                    local_ticket_id=row["local_ticket_id"],
                    version=row["version"],
                    due_at=utc(row["due_at"]),
                    owner_id=row["owner_id"],
                    state=row["state"],
                )
            )
        return items

    data = cases.page(c, x, "work", b, rights, rows)
    return {k: data[k] for k in ("items", "next_cursor")}


def assign(c, x, b, rights):
    tid = b["_target"]
    a = visible_task(c, x, tid, rights)
    require(a["version"] == b["version"] and a["state"] == "OPEN", 409, "WORK_CHANGED")
    if b["action"] == "REASSIGN" or x.actor != a["owner_id"]:
        rights = cases.shops(c, x, ["SUPERVISOR"])
        visible_task(c, x, tid, rights)
    if b["action"] == "COMPLETE":
        require(a["owner_id"] == b["owner_id"], 409, "OWNER_CHANGED")
        if a["reason"] == quota.ALLOCATION_WORK:
            quota.require_no_pending_outcome(c, a["return_id"])
        state = "DONE"
    else:
        state = "OPEN"
        require(datetime.fromisoformat(b["due_at"]) > now(), 422, "DUE_TIME")
        owner = c.execute(
            """select 1 from role_scope s where actor_id=%s and expires_at>clock_timestamp() and revoked_at is null and
        ((role_code in ('SUPERVISOR','REVIEWER') and shop_id=(select shop_id from return_case where return_id=%s)) or
        (role_code='SUPERVISOR' and %s::text is null and warehouse_id=(select warehouse_id from custody join station using(tenant_id,station_id) where local_ticket_id=%s)))""",
            (b["owner_id"], a["return_id"], a["return_id"], a["local_ticket_id"]),
        ).fetchone()
        require(owner, 403, "OWNER_SCOPE")
    hist = a["history"] + [dict(b, actor=x.actor, at=utc(now()), prior=a["owner_id"])]
    c.execute(
        "update assignment set owner_id=%s,due_at=%s,state=%s,version=version+1,history=%s where task_id=%s",
        (b["owner_id"], b["due_at"], state, Jsonb(hist), tid),
    )
    return Effect(
        dict(version=a["version"] + 1, task_id=tid, state=state),
        "ASSIGN",
        tid,
        a["version"] + 1,
        "WORK_CHANGED",
    )


def decide(c, x, b, rights):
    r = cases.case(c, b["_target"], rights)
    cases.current(r, b)
    require(r["status"] in ("WAIT_RETURN", "IN_REVIEW", "NEED_INFO", "OPEN"), 409, "NOT_REVIEWABLE")
    ev = cases.detail(c, r)["latest_eval"]
    require(b["eval_id"] == (ev["eval_id"] if ev else None), 409, "EVALUATION_CHANGED")
    action = b["action"]
    linked = cases.material(c, r)
    require(set(b["evidence_ids"]) <= {str(m["evidence_id"]) for m in linked}, 409, "UNRELATED_EVIDENCE")
    if action in ("APPROVE", "INSPECT_FIRST"):
        require(ev and ev["eval_id"] == str(evaluate(c, r)["latest_eval_id"]), 409, "REASSESS")
        require(r["deadline_at"] and r["deadline_at"] > now(), 409, "DEADLINE")
        if action == "APPROVE":
            cases.case(c, b["_target"], cases.shops(c, x, ["SUPERVISOR"]))
            require(
                not ev["reason_codes"]
                and ev["decision"] == "AUTO_APPROVE"
                and set(b["evidence_ids"]) == {str(m["evidence_id"]) for m in linked},
                409,
                "APPROVAL_BLOCKED",
            )
        else:
            require(
                r["kind"] == "RETURN_REFUND"
                and r["status"] == "WAIT_RETURN"
                and ev["decision"] == "INSPECT_FIRST",
                409,
                "CANNOT_WAIT",
            )
    if action == "CANCEL":
        quota.transfer(c, r, "CANCEL")
    if action in ("REQUEST_INFO", "ESCALATE"):
        cases.notify(c, x, r, "请求补证" if action == "REQUEST_INFO" else "升级复核")
    status = {
        "APPROVE": "DECIDED",
        "CANCEL": "CANCELLED",
        "REQUEST_INFO": "NEED_INFO",
        "ESCALATE": "IN_REVIEW",
        "INSPECT_FIRST": "WAIT_RETURN",
    }[action]
    fresh = cases.move(c, r, status)
    if action == "CANCEL":
        cases.finish_work(c, x, fresh)
    elif ev:
        c.execute(
            "update return_case set latest_eval_id=%s where return_id=%s", (ev["eval_id"], r["return_id"])
        )
        fresh["latest_eval_id"] = ev["eval_id"]
    cases.log_action(c, x, fresh, action, b, eval_id=b["eval_id"])
    return cases.event(cases.detail(c, fresh), "REVIEW_" + action, fresh)


def amend(c, x, b, rights):
    rid = b["_target"]
    r = cases.case(c, rid, rights)
    cases.current(r, b)
    action = b["action"]
    nums = b["tracking_numbers"]
    tracking = r["expected_tracking"]
    require(
        (action == "REPLACE_TRACKING") == bool(nums)
        and (action == "ADD_EVIDENCE") == bool(b["evidence_ids"]),
        422,
        "AMEND_FIELDS",
    )
    status = "IN_REVIEW"
    if action == "REOPEN":
        cases.case(c, rid, cases.shops(c, x, ["SUPERVISOR"]))
        require(r["status"] == "CLOSED", 409, "NOT_CLOSED")
    else:
        require(r["status"] in ("IN_REVIEW", "WAIT_RETURN", "NEED_INFO", "DECIDED"), 409, "CLOSED")
        if nums:
            require(
                r["kind"] == "RETURN_REFUND" and all(n.strip() and len(n) <= 256 for n in nums),
                422,
                "TRACKING",
            )
            tracking = nums
            if not cases.detail(c, r)["active_receipts"]:
                status = "WAIT_RETURN"
        if b["evidence_ids"]:
            require(
                set(b["evidence_ids"]) <= {str(m["evidence_id"]) for m in cases.material(c, r)},
                409,
                "UNRELATED_EVIDENCE",
            )
    c.execute(
        "update case_fact set valid=false,void_at=clock_timestamp() where return_id=%s and void_at is null",
        (rid,),
    )
    fresh = cases.move(c, r, status, tracking=tracking, reopen=action == "REOPEN")
    cases.log_action(
        c,
        x,
        fresh,
        action,
        dict(b, old_tracking=r["expected_tracking"], changed_at=utc(now())),
        eval_id=r["latest_eval_id"],
    )
    fresh = evaluate(c, fresh)
    return cases.event(cases.detail(c, fresh), "AMEND_" + action, fresh)


def fact(c, x, b, rights):
    rid = b["_target"]
    r = cases.case(c, rid, rights)
    cases.current(r, b)
    require(r["status"] not in ("CANCELLED", "CLOSED"), 409, "CLOSED")
    code = b["code"]
    act = b["action"]
    require((act == "RECORD") == (b["fact_id"] is None), 422, "FACT_TARGET")
    linked = cases.material(c, r)
    choose = set(b["evidence_ids"])
    require(choose <= {str(m["evidence_id"]) for m in linked}, 409, "UNRELATED_EVIDENCE")
    if act != "VOID":
        if code == "ALLOCATION":
            qty = quota.aggregate(b["lines"])
            existing = {
                a["package_line_id"]: a["reserved"]
                for a in c.execute("select * from return_line where return_id=%s", (rid,))
            }
            require(
                len(qty) == len(b["lines"])
                and qty
                and all(n <= existing.get(k, 0) for k, n in qty.items()),
                409,
                "ALLOCATION",
            )
        else:
            require(
                choose
                and not b["lines"]
                and any(m["intake_id"] and str(m["evidence_id"]) in choose for m in linked),
                409,
                "NEED_RECEIPT",
            )
            if code == "T01":
                obs = c.execute(
                    """select body->>'observed_tracking' n from inspection s join intake i using(tenant_id,intake_id) where s.return_id=%s and i.voided_at is null and s.status='MANUAL' and s.evidence_id=any(%s::uuid[])""",
                    (rid, list(choose)),
                ).fetchall()
                outbound = {m["manifest"]["scan_value"] for m in linked if not m["return_id"]}
                require(
                    r["expected_tracking"]
                    and any(
                        v["n"] and v["n"] not in r["expected_tracking"] and v["n"] not in outbound
                        for v in obs
                    ),
                    409,
                    "NO_CONFIRMED_MISMATCH",
                )
            if code == "S01":
                require(
                    {
                        m["manifest"]["purpose"]
                        for m in linked
                        if str(m["evidence_id"]) in choose
                        and m["integrity"] == "VERIFIED"
                        and any(a["role"] == "SEAL" for a in m["manifest"]["assets"])
                    }
                    == {"RETURN", "SHIPMENT"},
                    409,
                    "SEAL_MISSING",
                )
            if code == "C01":
                require(
                    len(r["expected_tracking"]) > sum(bool(m["intake_id"]) for m in linked),
                    409,
                    "COUNT_NOT_SHORT",
                )
    if act == "RECORD":
        fid = str(uuid4())
        require(
            not c.execute(
                "select 1 from case_fact where return_id=%s and code=%s and source_ref=%s and void_at is null",
                (rid, code, b["source_ref"]),
            ).fetchone(),
            409,
            "FACT_EXISTS",
        )
        c.execute(
            """insert into case_fact(tenant_id,fact_id,return_id,code,source_ref,body,actor_id,version,valid)
          values(%s,%s,%s,%s,%s,%s,%s,%s,false)""",
            (x.tenant, fid, rid, code, b["source_ref"], Jsonb(b), x.actor, r["version"] + 1),
        )
    else:
        fid = b["fact_id"]
        item = c.execute(
            "select * from case_fact where fact_id=%s and return_id=%s and void_at is null for update",
            (fid, rid),
        ).fetchone()
        require(
            item and all(item["body"][k] == b[k] for k in ("source_ref", "code", "evidence_ids", "lines")),
            409,
            "FACT_CHANGED",
        )
        if act == "CONFIRM":
            require(x.actor != item["actor_id"], 403, "SECOND_PERSON")
            require(not item["confirmed_by"], 409, "ALREADY_CONFIRMED")
            c.execute(
                "update case_fact set confirmed_by=%s,confirmed_at=clock_timestamp(),valid=true where fact_id=%s",
                (x.actor, fid),
            )
        else:
            c.execute("update case_fact set valid=false,void_at=clock_timestamp() where fact_id=%s", (fid,))
    fresh = cases.move(c, r, r["status"] if r["status"] != "DECIDED" else "IN_REVIEW")
    cases.log_action(c, x, fresh, "FACT_" + act, dict(b, fact_id=fid))
    evaluate(c, fresh)
    return cases.event(
        dict(fact_id=fid, case_version=fresh["version"], valid=act == "CONFIRM"), "FACT_" + act, fresh
    )

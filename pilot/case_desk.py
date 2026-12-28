"""Read-only, shop-scoped views for simulated case handling. Writes stay in v1."""

from fastapi import Request
from fastapi.responses import JSONResponse

from core import cases, feed
from core.common import now, utc
from core.returns.open import shape
from phase3.access import scope

STAFF = ("REVIEWER", "SUPERVISOR")
HEADERS = {"Cache-Control": "private, no-store"}


def queue(c):
    # Only order identifiers and counts are needed. Never expose raw scans in search.
    lines = c.execute(
        """select o.order_id, p.package_id, p.package_line_id, p.sku_id, p.unit,
          p.qty, p.reserved, p.consumed, p.qty-p.reserved-p.consumed as available
          from sale_order o join parcel_line p using(tenant_id,order_id)
          where o.shop_id='SHOP-A' and o.platform='DEMO' and p.active
          order by o.order_id, p.package_id, p.package_line_id"""
    ).fetchall()
    rows = []
    for r in c.execute(
        """select r.return_id, r.order_id, r.status, r.version, r.round_no, r.deadline_at,
          r.kind, r.reason_code, e.result->>'decision' decision,
          (e.result->>'final_risk_score')::int score,
          (select count(*) from assignment a where a.return_id=r.return_id and a.state='OPEN') pending
          from return_case r left join evaluation e on e.tenant_id=r.tenant_id
          and e.return_id=r.return_id and e.eval_id=r.latest_eval_id
          and e.result->'is_shadow_mode'='false'::jsonb
          where r.shop_id='SHOP-A'
          order by (r.status in ('CANCELLED','CLOSED')),r.deadline_at nulls first,r.return_id"""
    ):
        rows.append(
            dict(
                shape(r, True),
                **{k: r[k] for k in ("order_id", "kind", "reason_code", "decision", "score", "pending")},
            )
        )
    return dict(lines=lines, rows=rows, as_of=utc(now()))


def detail(c, x, rid):
    # Acquire the same case lock as reviews and amendments before reading all sections.
    r = cases.case(c, rid, ["SHOP-A"])
    state = cases.detail(c, r)
    materials = feed.materials(c, x, rid)
    purpose = {str(m["evidence_id"]): m["manifest"]["purpose"] for m in cases.material(c, r)}
    for m in materials["items"]:
        m["purpose"] = purpose[m["evidence_id"]]
    for task in materials["pending"]:
        task["reason"] = c.execute(
            "select reason from assignment where task_id=%s", (task["task_id"],)
        ).fetchone()["reason"]
    lines = c.execute(
        """select p.package_id,l.package_line_id,l.qty,l.reserved,l.consumed,l.released
        from return_line l join parcel_line p using(tenant_id,order_id,package_line_id)
        where l.return_id=%s order by p.package_id,l.package_line_id""",
        (rid,),
    ).fetchall()
    actions = [
        dict(row, created_at=utc(row["created_at"]))
        for row in c.execute(
            """select case_version, actor_id, action, created_at,
            case when action in ('REQUEST_INFO','ESCALATE','CANCEL','APPROVE','INSPECT_FIRST',
            'ADD_EVIDENCE','REPLACE_TRACKING','REOPEN') then body->>'reason' else null end as reason
            from case_action where return_id=%s order by case_version desc""",
            (rid,),
        )
    ]
    facts = [
        dict(row, fact_id=str(row["fact_id"]))
        for row in c.execute(
            """select fact_id,code,actor_id,source_ref,valid,confirmed_by,
            body->'evidence_ids' evidence_ids,body->'lines' lines,body->>'reason' reason
            from case_fact where return_id=%s and void_at is null order by fact_id""",
            (rid,),
        )
    ]
    pending_outcomes = c.execute(
        """select reference,payload->>'outcome_code' outcome_code,payload->>'occurred_at' occurred_at
           from outcome_inbox where return_id=%s and round_no=%s and source='PLATFORM'
           and state='PENDING' order by reference""",
        (rid, r["round_no"]),
    ).fetchall()
    return dict(
        state,
        pending_outcomes=pending_outcomes,
        kind=r["kind"],
        reason_code=r["reason_code"],
        lines=lines,
        actions=actions,
        facts=facts,
        materials=materials,
    )


def install(env):
    @env.app.get("/workbench/cases")
    def index(request: Request):
        with scope(env, request, STAFF) as (c, _x, _):
            return JSONResponse(queue(c), headers=HEADERS)

    @env.app.get("/workbench/cases/{rid}")
    def item(request: Request, rid: str):
        with scope(env, request, STAFF) as (c, x, _):
            return JSONResponse(detail(c, x, rid), headers=HEADERS)

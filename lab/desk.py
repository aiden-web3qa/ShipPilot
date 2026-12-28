"""Local-only projection. Public V1.1 reads stay within the fixed schemas."""

import json

from fastapi import HTTPException, Request

from core import cases
from core.common import Problem, now, utc
from core.uow import Context
from edge.runtime import transaction


def attach(env, check):
    @env.app.get("/lab/desk")
    def desk(request: Request, rid: str = "", actor: str = "lead"):
        check(request)
        if hasattr(env, "accounts"):
            actor = request.state.principal["username"]
            rid = ""
        elif actor not in ("reviewer", "both", "lead"):
            raise HTTPException(403)
        ctx = Context("DEMO", actor, "desk")
        with env.app.state.db.transaction("DEMO") as c:
            rights = cases.shops(c, ctx)
            data = dict(
                materials=[],
                history=[],
                actions=[],
                tasks=[],
                reviews=[],
                case=None,
                server=utc(now()),
                slots=[],
                pending=[],
                frozen=[],
                comparison=None,
            )
            for u in c.execute(
                """select a.*,u.slot from assignment a left join custody u using(tenant_id,local_ticket_id)
              left join return_case r using(tenant_id,return_id)
              where a.state='OPEN' and (r.shop_id=any(%s) or (a.return_id is null and %s)) order by due_at limit 80""",
                (rights, actor != "reviewer"),
            ):
                data["tasks"].append(
                    dict(
                        id=str(u["task_id"]), reason=u["reason"], slot=u["slot"], late=u["due_at"] <= now()
                    )
                )
            if actor != "reviewer":
                for t in c.execute(
                    """select t.*,e.mapping_version,e.version as ev from binding_task t join evidence e using(tenant_id,evidence_id) order by t.created_at desc limit 100"""
                ):
                    from core.binding import visible

                    if visible(c, ctx, t, rights):
                        data["reviews"].append(
                            dict(
                                id=str(t["task_id"]),
                                old=t["impact"]["old"],
                                status=t["status"],
                                reason=(t["resolution"] or t["proposed"])["reason"],
                                target=t["proposed"]["to_package_id"],
                            )
                        )
                for h in c.execute(
                    """select h.hold_id,e.evidence_id from hold h join evidence e using(tenant_id,evidence_id) join binding b using(tenant_id,evidence_id,mapping_version) left join sale_order o using(tenant_id,order_id) where h.released_at is null and (b.order_id is null or o.shop_id=any(%s))""",
                    (rights,),
                ):
                    data["frozen"].append(dict(id=str(h["hold_id"]), eid=str(h["evidence_id"])))
            if rid:
                try:
                    r = cases.case(c, rid, rights, False)
                except Problem as exc:
                    raise HTTPException(exc.status) from exc
                data["case"] = cases.detail(c, r)
                data["tracking"] = r["expected_tracking"]
                data["kind"] = r["kind"]
                for a in cases.material(c, r):
                    m = a["manifest"]
                    w = m["weight"]
                    if (
                        a["mapping_version"] > 1
                        and c.execute(
                            "select 1 from binding join sale_order using(tenant_id,order_id) where evidence_id=%s and not(shop_id=any(%s))",
                            (a["evidence_id"], rights),
                        ).fetchone()
                    ):
                        continue
                    data["materials"].append(
                        dict(
                            id=str(a["evidence_id"]),
                            ticket=a["local_ticket_id"],
                            purpose=m["purpose"],
                            mapping=a["mapping_version"],
                            intake=str(a["intake_id"]) if a["intake_id"] else None,
                            gross=w["gross_weight_g"],
                            net=w["net_weight_g"],
                            weight=w["weight_version"],
                            assets=[i["asset_id"] for i in m["assets"]],
                            missing=a["missing_items"],
                            integrity=a["integrity"],
                            at=m["recorded_at"],
                        )
                    )
                for a in c.execute(
                    """select s.* from inspection s join intake i using(tenant_id,intake_id) where s.return_id=%s and i.voided_at is null order by created_at desc""",
                    (rid,),
                ):
                    data["history"].append(
                        dict(
                            id=str(a["inspect_id"]),
                            eid=str(a["evidence_id"]),
                            at=utc(a["created_at"]),
                            status=a["status"],
                            scope=a["body"]["scope"],
                            notes=a["body"]["condition_notes"],
                            revision=a["revision"],
                        )
                    )
                for a in c.execute(
                    "select * from case_action where return_id=%s order by case_version desc", (rid,)
                ):
                    data["actions"].append(
                        dict(
                            version=a["case_version"],
                            type=a["action"],
                            reason=a["body"].get("reason") or a["body"].get("outcome_code"),
                            actor=a["actor_id"],
                        )
                    )
                if r["latest_eval_id"]:
                    data["comparison"] = c.execute(
                        "select input_snapshot from evaluation where eval_id=%s", (r["latest_eval_id"],)
                    ).fetchone()["input_snapshot"]["comparison"]
                for o in c.execute(
                    "select source,reference,state from outcome_inbox where return_id=%s", (rid,)
                ):
                    data["pending"].append(o)
        with transaction(env.edge) as edge:
            for line in edge.execute("select body from custody_outbox"):
                b = json.loads(line["body"])
                if any(i["ticket"] == b["local_ticket_id"] for i in data["materials"]):
                    data["slots"].append(b)
        return data

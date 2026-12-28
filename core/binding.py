from uuid import uuid4

from psycopg.types.json import Jsonb

from core import cases
from core.common import now, require, utc
from core.evidence.register import record
from core.uow import Effect


def authorized(c, x, e, proposal, rights):
    origin = c.execute(
        """select 1 from station s join role_scope v using(tenant_id,warehouse_id)
    where station_id=%s and actor_id=%s and role_code='SUPERVISOR' and revoked_at is null and expires_at>clock_timestamp()""",
        (e["station_id"], x.actor),
    ).fetchone()
    if not origin:
        return False
    orders = {n for n in (e["order_id"], proposal.get("to_order_id")) if n}
    return (
        len(orders)
        == c.execute(
            "select count(*) n from sale_order where order_id=any(%s) and shop_id=any(%s)",
            (list(orders), rights),
        ).fetchone()["n"]
    )


def task(c, tid, lock=False):
    t = c.execute(
        "select * from binding_task where task_id=%s" + (" for update" if lock else ""), (tid,)
    ).fetchone()
    require(t, 404, "NOT_VISIBLE")
    return t


def authorize(c, x, op, target, b, rights):
    if op == "resolveBinding":
        t = task(c, target)
        target = str(t["evidence_id"])
        b = t["proposed"]
    require(authorized(c, x, record(c, target), b, rights), 404, "NOT_VISIBLE")


def visible(c, x, t, rights):
    e = record(c, str(t["evidence_id"]))
    return authorized(c, x, e, t["proposed"], rights) and all(o in rights for o in t["impact"]["shops"])


def view(t):
    return dict(
        binding_request_id=str(t["task_id"]),
        version=t["version"],
        evidence_id=str(t["evidence_id"]),
        status=t["status"],
        mapping_version=(t["resolution"] or {}).get(
            "mapping_version", t["proposed"]["from_mapping_version"]
        ),
        applicant_ref=t["applicant"],
        proposed=t["proposed"],
        affected_returns=t["impact"]["returns"],
        affected_exports=t["impact"]["exports"],
    )


def replay(c, x, prior, rights):
    t = task(c, prior["binding_request_id"])
    require(visible(c, x, t, rights), 404, "NOT_VISIBLE")
    return view(t)


def pending(c, x, params):
    rights = cases.shops(c, x, ["SUPERVISOR"])
    status = params.get("status", "PENDING")
    require(status in ("PENDING", "RESOLVED", "STALE", "REJECTED"), 422, "BAD_STATUS")

    def rows():
        return [
            view(r)
            for r in c.execute(
                "select * from binding_task where status=%s order by created_at,task_id", (status,)
            )
            if visible(c, x, r, rights)
        ]

    data = cases.page(c, x, "bindings", params, rights, rows)
    for item in data["items"]:
        require(visible(c, x, task(c, item["binding_request_id"]), rights), 409, "STALE_CURSOR")
    return data


def impact(c, e, b):
    rid = b["to_return_id"]
    purpose = e["manifest"]["purpose"]
    require((purpose == "RETURN") == (rid is not None), 409, "PURPOSE")
    parcel = c.execute(
        "select * from parcel where order_id=%s and package_id=%s and active",
        (b["to_order_id"], b["to_package_id"]),
    ).fetchone()
    require(parcel, 409, "INVALID_TARGET")
    if rid:
        require(
            c.execute(
                """select 1 from return_case r join return_line l using(tenant_id,return_id,order_id)
        join parcel_line p using(tenant_id,order_id,package_line_id)
        where r.return_id=%s and r.order_id=%s and p.package_id=%s and r.kind='RETURN_REFUND'
        and r.status not in ('CLOSED','CANCELLED')""",
                (rid, b["to_order_id"], b["to_package_id"]),
            ).fetchone(),
            409,
            "BAD_RETURN",
        )
    caseset = {v for v in (e["return_id"], rid) if v}
    if purpose == "SHIPMENT":
        caseset.update(
            row["return_id"]
            for row in c.execute(
                """select distinct l.return_id from return_line l join parcel_line p using(tenant_id,package_line_id,order_id) where p.package_id=any(%s)""",
                ([v for v in (e["package_id"], b["to_package_id"]) if v],),
            )
        )
    returns = sorted(caseset)
    for r in returns:
        cases.case(c, r)
    exports = [
        str(a["export_id"])
        for a in c.execute(
            """select export_id from export_job where return_id=any(%s)
     or snapshot::text like %s order by export_id for update""",
            (returns, "%" + str(e["evidence_id"]) + "%"),
        )
    ]
    involved = sorted(
        {
            i["shop_id"]
            for i in c.execute(
                "select shop_id from sale_order where order_id=any(%s) union select shop_id from return_case where return_id=any(%s)",
                ([o for o in (e["order_id"], b["to_order_id"]) if o], returns),
            )
        }
    )
    return dict(
        returns=returns,
        exports=exports,
        shops=involved,
        old={k: e[k] for k in ("order_id", "package_id", "return_id")},
    )


def request(c, x, b, rights):
    eid = b["_target"]
    e = record(c, eid, True)
    require(authorized(c, x, e, b, rights), 404, "NOT_VISIBLE")
    require(
        e["version"] == b["evidence_version"] and (b["from_mapping_version"] or 0) == e["mapping_version"],
        409,
        "MAPPING_CHANGED",
    )
    require(any(e[k] != b["to_" + k] for k in ("package_id", "order_id", "return_id")), 409, "UNCHANGED")
    require(e["integrity"] not in ("QUARANTINED", "SIGN_PENDING", "VERIFYING"), 409, "EVIDENCE_BUSY")
    scope = impact(c, e, b)
    require(set(scope["shops"]) <= set(rights), 403, "SCOPE")
    t = c.execute(
        """insert into binding_task(tenant_id,task_id,evidence_id,version,proposed,impact,applicant,status)
      values(%s,%s,%s,1,%s,%s,%s,'PENDING') on conflict do nothing returning *""",
        (
            x.tenant,
            uuid4(),
            eid,
            Jsonb({k: v for k, v in b.items() if k != "_target"}),
            Jsonb(scope),
            x.actor,
        ),
    ).fetchone()
    require(t, 409, "PENDING_APPROVAL")
    revoke_permits(c, eid)
    return Effect(view(t), "BINDING_REQUEST", eid, e["version"], "BINDING_PENDING")


def revoke_permits(c, eid):
    c.execute(
        "update release_permit set state='REVOKED',version=version+1 where evidence_id=%s and state in ('ISSUED','CONFIRMED')",
        (eid,),
    )


def resolve(c, x, b, rights):
    tid = b["_target"]
    eid = str(task(c, tid)["evidence_id"])
    e = record(c, eid, True)
    t = task(c, tid, True)
    p = t["proposed"]
    require(visible(c, x, t, rights), 404, "NOT_VISIBLE")
    require(t["applicant"] != x.actor, 403, "SECOND_PERSON")
    require(
        t["status"] == "PENDING"
        and t["version"] == b["request_version"]
        and b["expected_evidence_version"] == p["evidence_version"],
        409,
        "REQUEST_CHANGED",
    )
    mv = e["mapping_version"]
    state = "REJECTED"
    if b["action"] == "ACCEPT":
        stale = e["version"] != p["evidence_version"] or mv != (p["from_mapping_version"] or 0)
        if not stale:
            from core.common import Problem

            try:
                current = impact(c, e, p)
            except Problem as exc:
                if exc.code not in ("INVALID_TARGET", "BAD_RETURN"):
                    raise
                stale = True
            else:
                stale = current != t["impact"]
        if stale:
            state = "STALE"
        else:
            state = "RESOLVED"
            mv += 1
            change(c, x, e, p, t, mv, b["reason"])
    row = c.execute(
        """update binding_task set status=%s,reviewer=%s,version=version+1,resolution=%s where task_id=%s returning *""",
        (state, x.actor, Jsonb(dict(b, mapping_version=mv, at=utc(now()))), tid),
    ).fetchone()
    return Effect(
        view(row),
        "BINDING_" + state,
        eid,
        e["version"] + int(state == "RESOLVED"),
        "BINDING_" + state,
        dict(reason=b["reason"], task=tid),
    )


def change(c, x, e, p, t, mv, reason):
    eid = e["evidence_id"]
    c.execute(
        "update binding set ended_at=clock_timestamp() where evidence_id=%s and ended_at is null", (eid,)
    )
    c.execute(
        "insert into binding values(%s,%s,%s,%s,%s,%s,clock_timestamp(),null,%s)",
        (x.tenant, eid, mv, p["to_order_id"], p["to_package_id"], p["to_return_id"], reason),
    )
    c.execute(
        "update evidence set version=version+1,mapping_version=%s,binding_status='BOUND' where evidence_id=%s",
        (mv, eid),
    )
    revoke_permits(c, eid)
    ids = t["impact"]["exports"]
    c.execute(
        "update access_grant set revoked_at=clock_timestamp() where revoked_at is null and (asset_id in(select asset_id from asset where evidence_id=%s) or export_id=any(%s::uuid[]))",
        (eid, ids),
    )
    c.execute(
        "update export_job set status='REVOKED',version=version+1 where export_id=any(%s::uuid[]) and status not in ('REVOKED','EXPIRED')",
        (ids,),
    )
    c.execute("update delivery set correction_due=true where export_id=any(%s::uuid[])", (ids,))
    if ids:
        from core.grants import corrections

        corrections(c, x, ids)
    for row in c.execute(
        "update intake set voided_at=clock_timestamp() where evidence_id=%s and voided_at is null returning *",
        (eid,),
    ):
        c.execute("update custody set state='HELD' where local_ticket_id=%s", (row["local_ticket_id"],))
        cases.notify(c, x, None, "改绑后重新交接", row["local_ticket_id"], e["station_id"])
    for rid in t["impact"]["returns"]:
        old = cases.case(c, rid)
        status = old["status"]
        if status not in ("CANCELLED", "CLOSED"):
            status = (
                "IN_REVIEW"
                if old["kind"] == "REFUND_ONLY" or cases.detail(c, old)["active_receipts"]
                else "WAIT_RETURN"
            )
        r = cases.move(c, old, status)
        cases.log_action(
            c,
            x,
            r,
            "REBIND",
            dict(task=str(t["task_id"]), mapping_version=mv, reason=reason),
            eval_id=old["latest_eval_id"],
        )
        c.execute(
            "update case_fact set valid=false,void_at=clock_timestamp() where return_id=%s and void_at is null",
            (rid,),
        )
        c.execute(
            """insert into job(tenant_id,job_id,kind,business_key,input_ref,state) values(%s,%s,'REEVALUATE',%s,%s,'WAIT')""",
            (
                x.tenant,
                uuid4(),
                rid + ":" + str(r["version"]),
                Jsonb(dict(return_id=rid, version=r["version"])),
            ),
        )
        if ids:
            cases.notify(c, x, r, "归属变化，核查外发副本并更正")
    c.execute("delete from feed_snapshot")
    c.execute("delete from return_page")

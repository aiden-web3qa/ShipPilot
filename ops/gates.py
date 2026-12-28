"""Shop gates default to closed. An explicit pause prevents new work but permits safety actions."""

from uuid import uuid4

import psycopg
from psycopg.rows import dict_row

from core import audit, uow
from core.common import require, utc


def check(c, x, op, b):
    if op in (
        "requestView",
        "grantExport",
        "revokeExport",
        "setHold",
        "lookupParcel",
        "recheckShift",
        "authorizePart",
        "finishUpload",
        "startUpload",
    ):
        return
    shops = set()
    if b.get("shop_id"):
        shops.add(b["shop_id"])
    if b.get("order_id"):
        item = c.execute("select shop_id from sale_order where order_id=%s", (b["order_id"],)).fetchone()
        if item:
            shops.add(item["shop_id"])
    if op in (
        "requestExport",
        "applySettlement",
        "receiveReturn",
        "submitInspection",
        "reviewCase",
        "amendCase",
        "recordFact",
        "recordOutcome",
    ):
        row = c.execute(
            "select shop_id from return_case where return_id=%s", (b.get("return_id") or b.get("_target"),)
        ).fetchone()
        if row:
            shops.add(row["shop_id"])
    if op in ("requestBinding", "resolveBinding"):
        if op == "resolveBinding":
            task = c.execute("select impact from binding_task where task_id=%s", (b["_target"],)).fetchone()
            if task:
                shops.update(task["impact"]["shops"])
        else:
            shops.update(
                i["shop_id"]
                for i in c.execute(
                    """select shop_id from sale_order where order_id=%s or order_id in (select order_id from binding where evidence_id=%s and ended_at is null)""",
                    (b["to_order_id"], b["_target"]),
                )
            )
    if not shops:
        shops = {
            i["shop_id"]
            for i in c.execute(
                "select shop_id from role_scope where actor_id=%s and revoked_at is null and expires_at>now()",
                (x.actor,),
            )
        }
    require(
        shops
        and shops
        <= {r["shop_id"] for r in c.execute("select shop_id from service_gate where write_enabled")},
        503,
        "WRITES_PAUSED",
    )


def switch(owner, tenant, shop, version, enable, reason, actor="lab-operator"):
    with psycopg.connect(owner, row_factory=dict_row) as c:
        from core.db import scope

        scope(c, tenant)
        require(reason.strip(), 422, "NEED_REASON")
        r = c.execute(
            """update service_gate set revision=revision+1,write_enabled=%s,recycle_enabled=false,submission_enabled=false,workers_enabled=%s,reason=%s where tenant_id=%s and shop_id=%s and revision=%s returning revision""",
            (enable, enable, reason, tenant, shop, version),
        ).fetchone()
        if not r:
            from core.common import Problem

            raise Problem(409, "STALE_GATE")
        audit.append(
            c,
            uow.Context(tenant, actor, str(uuid4())),
            "PILOT_GATE",
            shop,
            dict(revision=r["revision"], enabled=enable, reason=reason),
        )
        return r["revision"]


def metrics(c):
    s = c.execute(
        """select count(*) jobs,min(available_at) oldest,count(*) filter(where state='FAILED') failed from job where state in ('WAIT','RUNNING','FAILED')"""
    ).fetchone()
    return dict(
        jobs=s["jobs"],
        oldest=utc(s["oldest"]) if s["oldest"] else None,
        failed=s["failed"],
        waiting_sign=c.execute(
            "select count(*) n from evidence where integrity in ('SIGN_PENDING','QUARANTINED')"
        ).fetchone()["n"],
        due=c.execute(
            "select count(*) n from return_case where status not in ('CANCELLED','CLOSED') and (deadline_at is null or deadline_at<now()+interval '2 hours')"
        ).fetchone()["n"],
        unpublished=c.execute("select count(*) n from outbox where stream_seq is null").fetchone()["n"],
        gates=c.execute("select * from service_gate order by shop_id").fetchall(),
    )


def readiness(c, deps):
    c.execute("set local search_path=ship_p1,pg_catalog")
    c.execute("select stream_seq,published_at from outbox limit 0")
    c.execute(
        "select gate.shop_id,e.output_ref,a.approved_input from service_gate gate,export_job e,export_approval a limit 0"
    )
    require(
        deps.storage and deps.exports and deps.storage.root.is_dir() and deps.exports.root.is_dir(),
        503,
        "STORAGE",
    )
    c.execute("select set_config('app.tenant_id',%s,true)", (deps.exports.tenant,))
    require(c.execute("select 1 from service_gate where read_enabled limit 1").fetchone(), 503, "ISOLATED")
    stats = metrics(c)
    require(stats["jobs"] < 10000 and stats["failed"] < 100 and stats["unpublished"] < 50000, 503, "QUEUE")
    return {k: stats[k] for k in ("jobs", "failed", "unpublished")}

"""A store supervisor's operational view, available only in the isolated pilot."""

import json
import threading

import psycopg
from fastapi import Request
from psycopg.types.json import Jsonb

from core import audit, grants, uow
from core.common import now, require, utc
from core.evidence.register import uuid_text
from edge.runtime import transaction
from phase3.access import scope
from pilot import gate, watch

STAFF = ("SUPERVISOR",)
SHOP = "SHOP-A"
WAREHOUSE = "WH1"
ROOT = "/workbench/management"
FIELDS = {
    "GATE": {"revision", "enable", "reason"},
    "TEST": {"station", "checked_at"},
    "NOTICE": {"delivery_id", "reference"},
}


def overview(env, c):
    # Current bindings only. Unbound warehouse material cannot be attributed to a shop.
    counts = c.execute(
        """with orders as (select order_id from sale_order where shop_id=%s),
        cases as (select * from return_case where shop_id=%s),
        current_evidence as (
          select e.* from evidence e where exists
          (select 1 from binding b join orders using(order_id)
           where b.evidence_id=e.evidence_id and b.ended_at is null))
        select count(*) cases,
          count(*) filter(where status not in ('CANCELLED','CLOSED')) active,
          count(*) filter(where status='WAIT_RETURN') waiting,
          count(*) filter(where status='IN_REVIEW') reviewing,
          count(*) filter(where status='NEED_INFO') gaps,
          count(*) filter(where status not in ('CANCELLED','CLOSED') and deadline_at is null) unknown,
          count(*) filter(where status not in ('CANCELLED','CLOSED')
              and deadline_at<now()+interval '2 hours') due,
          (select count(*) from orders) orders,
          (select count(*) from parcel join orders using(order_id) where active) parcels,
          (select count(*) from current_evidence) evidence,
          (select count(*) from current_evidence where integrity in ('SIGN_PENDING','QUARANTINED')) flagged,
          (select count(*) from export_job join cases using(return_id) where export_job.status in ('FAILED','BLOCKED')) blocked
        from cases""",
        (SHOP, SHOP),
    ).fetchone()
    staff = c.execute(
        """select actor_id,role_code,expires_at,case when revoked_at is not null then 'REVOKED'
        when expires_at<=clock_timestamp() then 'EXPIRED' else 'ACTIVE' end status
        from role_scope where shop_id=%s and warehouse_id=%s order by role_code,actor_id""",
        (SHOP, WAREHOUSE),
    ).fetchall()
    if hasattr(env, "accounts"):
        from pilot.account_roles import PERMISSIONS

        staff = [
            dict(
                actor_id=row["username"],
                role_code=right,
                permission=PERMISSIONS[right],
                expires_at=row["expires_at"],
                status="REVOKED"
                if not row["enabled"]
                else "EXPIRED"
                if row["expires_at"] and row["expires_at"] <= utc(now())
                else "LOCKED"
                if row["locked_until"]
                else "PENDING"
                if row["must_change"]
                else "ACTIVE",
            )
            for row in env.accounts.directory()
            for right in row["permissions"]
            if right != "accounts"
        ]
    notices = c.execute(
        """select k.delivery_id,k.recipient_ref,k.owner_id,k.due_at,j.return_id
        from correction k join delivery d using(tenant_id,delivery_id)
        join export_job j using(tenant_id,export_id) join return_case r using(tenant_id,return_id)
        where k.notified_at is null and r.shop_id=%s order by k.due_at,k.delivery_id""",
        (SHOP,),
    ).fetchall()
    # A station may handle unbound parcels. Expose only health and aggregate work counts.
    sites = {}
    with transaction(env.edge) as edge:
        for station in gate.OWNERS:
            state = watch.view(env, edge, *watch.load(edge, station))
            state["snapshot"].pop("ledger_sha256")
            state["snapshot"].pop("discrepancies")
            if state["incident"]:
                state["incident"].pop("affected", None)
            state["recent"] = [
                {k: e[k] for k in ("revision", "action", "at", "actor")} for e in state["recent"]
            ]
            checked = env.supervisor.checks[station]
            state["device"] = {
                k: checked[k]
                for k in ("at", "last_good", "firmware", "serials", "calibration_mg", "issues", "fallback")
            }
            sites[station] = state
    return dict(
        at=utc(now()),
        simulated=True,
        production_open=False,
        shop=SHOP,
        warehouse=WAREHOUSE,
        counts=counts,
        staff=staff,
        notices=notices,
        sites=sites,
        gate=grants.gate(c, SHOP, "read"),
        storage=env.supervisor.storage(),
    )


def trail(env, c):
    # Validate the complete chain first, then disclose only actions with positive shop attribution.
    try:
        rows = audit.audit_rows(env.dsns["inspector"], "DEMO")
        audit.validate_chain(rows, None, None, "DEMO")
    except (ValueError, KeyError, TypeError, AttributeError, psycopg.Error):
        return dict(verified=False, events=[])
    orders = {r["order_id"] for r in c.execute("select order_id from sale_order where shop_id=%s", (SHOP,))}
    cases = {
        r["return_id"] for r in c.execute("select return_id from return_case where shop_id=%s", (SHOP,))
    }
    deliveries = {
        str(r["delivery_id"])
        for r in c.execute(
            """select delivery_id from delivery
        join export_job using(tenant_id,export_id) join return_case using(tenant_id,return_id)
        where shop_id=%s""",
            (SHOP,),
        )
    }
    events = []
    for row in reversed(rows):
        action, resource = row["action"], row["resource_id"]
        if action in ("PILOT_GATE", "MANAGEMENT_TEST") and resource == SHOP:
            payload = json.loads(bytes(row["canonical_body"]))["payload_json"]
            if action == "PILOT_GATE":
                detail = (
                    ("恢复模拟写入" if payload.get("enabled") else "暂停新增")
                    + " · "
                    + payload.get("reason", "")
                )
            else:
                detail = payload["station"] + " · " + ("自检异常" if payload["issues"] else "自检通过")
        elif action == "ORDER_APPLIED" and resource in orders:
            detail = "导入订单"
        elif (
            resource in cases
            and action.startswith(
                ("RETURN_", "REVIEW_", "INTAKE_", "AMEND_", "FACT_", "OUTCOME_", "INSPECTED")
            )
            and action != "RETURN_VIEW"
        ):
            detail = "售后处理"
        elif action == "CORRECTION_NOTICE" and resource in deliveries:
            detail = "登记更正凭据"
        else:
            continue
        events.append(
            dict(
                action=action,
                actor=row["actor_id"],
                resource=resource,
                detail=detail,
                at=utc(row["created_at"]),
                request=str(row["request_id"]),
            )
        )
    return dict(verified=True, events=events)


def validate(body):
    action = body.get("action")
    require(
        isinstance(action, str) and action in FIELDS and set(body) == FIELDS[action] | {"action"},
        422,
        "FIELDS",
    )
    if action == "GATE":
        require(
            type(body["revision"]) is int
            and 1 <= body["revision"] < 2**53
            and type(body["enable"]) is bool,
            422,
            "FIELDS",
        )
    elif action == "TEST":
        require(isinstance(body["station"], str) and body["station"] in gate.OWNERS, 422, "STATION")
    else:
        require(isinstance(body["delivery_id"], str), 422, "FIELDS")
        uuid_text(body["delivery_id"])
    field = {"GATE": "reason", "TEST": "checked_at", "NOTICE": "reference"}[action]
    value = body[field]
    require(
        isinstance(value, str)
        and value.strip()
        and value.isprintable()
        and len(value) <= (200 if action == "GATE" else 120),
        422,
        "FIELDS",
    )


def command(env, c, x, b):
    from pilot.api import switch_shop

    if b["action"] == "GATE":
        gate_now = grants.gate(c, SHOP, "read")
        require(
            b["revision"] == gate_now["revision"] and b["enable"] != gate_now["write_enabled"],
            409,
            "STALE_GATE",
        )
        revision = switch_shop(env, b["revision"], b["enable"], b["reason"].strip(), x.actor)
        return dict(revision=revision)
    if b["action"] == "TEST":
        station = b["station"]
        with env.local.lock:
            require(env.supervisor.checks[station]["at"] == b["checked_at"], 409, "STALE_DEVICE")
            result = env.supervisor.check(station)
        detail = dict(station=station, at=result["at"], issues=result["issues"])
        audit.append(c, x, "MANAGEMENT_TEST", SHOP, detail)
        return detail
    did = b["delivery_id"]
    require(
        c.execute(
            """select 1 from delivery join export_job using(tenant_id,export_id)
        join return_case using(tenant_id,return_id) where delivery_id=%s and shop_id=%s""",
            (did, SHOP),
        ).fetchone(),
        404,
        "NOT_VISIBLE",
    )
    return grants.notice(c, x, did, b["reference"].strip())


def install(env):
    # One process owns this pilot and both stations. Keep the command response for safe retries.
    lock = threading.Lock()

    if env.pilot:

        @env.app.get(ROOT + "/health")
        def health(request: Request):
            require(hasattr(env, "accounts"), 404, "NOT_VISIBLE")
            with scope(env, request, ("OPS",)):
                return dict(
                    sites={
                        s: {
                            k: env.supervisor.checks[s][k]
                            for k in (
                                "at",
                                "last_good",
                                "firmware",
                                "serials",
                                "calibration_mg",
                                "issues",
                                "fallback",
                            )
                        }
                        for s in gate.OWNERS
                    }
                )

    @env.app.get(ROOT + "/state")
    def state(request: Request):
        with scope(env, request, STAFF) as (c, _, __):
            return overview(env, c)

    @env.app.get(ROOT + "/audit")
    def history(request: Request):
        with scope(env, request, ("AUDITOR",) if hasattr(env, "accounts") else STAFF) as (c, _, __):
            return trail(env, c)

    @env.app.post(ROOT + "/actions")
    def apply(request: Request, b: dict):
        # A supervisor must be able to check the hardware and restore a paused simulation.
        with lock, scope(env, request, STAFF) as (c, x, _):
            validate(b)
            idem = uuid_text(request.headers.get("idempotency-key", ""))
            ident, fp = uow.command_key(x, "managePilot", idem, b)
            prior = uow.committed(c, ident, fp)
            if prior:
                return prior["result_ref"]
            result = command(env, c, x, b)
            c.execute(
                """insert into command_log(tenant_id,actor_id,operation,idem_key,command_id,digest,
                status_code,result_ref) values(%s,%s,%s,%s,%s,%s,200,%s)""",
                (*ident, x.command_id, fp, Jsonb(result)),
            )
            return result

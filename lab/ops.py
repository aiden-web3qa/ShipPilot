import shutil

import psycopg
from fastapi import HTTPException, Request

from core import audit
from core.common import Problem
from edge.runtime import transaction
from ops.gates import metrics, switch


def attach(env, check):
    @env.app.get("/lab/ops")
    def overview(request: Request):
        check(request)
        with env.app.state.db.transaction("DEMO") as c:
            result = metrics(c)
            result["notices"] = (
                c.execute("""select k.delivery_id,k.recipient_ref,k.owner_id,k.due_at,j.return_id
               from correction k join delivery d using(tenant_id,delivery_id)
               join export_job j using(tenant_id,export_id) join return_case r using(tenant_id,return_id)
               where k.notified_at is null and exists(select 1 from role_scope s where s.shop_id=r.shop_id
                 and s.actor_id='lead' and s.role_code='SUPERVISOR' and s.revoked_at is null and s.expires_at>now())
               order by k.due_at,k.delivery_id""").fetchall()
            )
        with transaction(env.edge) as c:
            result["pending"] = c.execute(
                "select count(*) from transfer where state<>'VERIFIED'"
            ).fetchone()[0]
        result["free"] = shutil.disk_usage(env.root).free
        result["stations"] = {k: env.supervisor.problems(k) for k in ["ST-03", "RC-02"]}
        try:
            rows = audit.audit_rows(env.dsns["inspector"], "DEMO")
            audit.validate_chain(rows, None, None, "DEMO")
            result["audit"] = "一致，外部锚点另验"
        except (ValueError, psycopg.Error):
            result["audit"] = "异常，暂停外发"
        return result

    @env.app.post("/lab/notices")
    def register_notice(request: Request, body: dict):
        from uuid import uuid4

        from core import grants, uow
        from core.evidence.register import uuid_text

        check(request)
        try:
            with env.app.state.db.transaction("DEMO") as c:
                return grants.notice(
                    c,
                    uow.Context("DEMO", "lead", str(uuid4())),
                    uuid_text(str(body.get("delivery_id"))),
                    body.get("reference"),
                )
        except Problem as e:
            raise HTTPException(e.status, e.code) from e

    @env.app.post("/lab/gates")
    def toggle(request: Request, body: dict):
        check(request)
        if (
            body.get("shop") not in ("SHOP-A", "SHOP-B")
            or not isinstance(body.get("enable"), bool)
            or not isinstance(body.get("reason"), str)
        ):
            raise HTTPException(422)
        try:
            if env.pilot and body["shop"] == "SHOP-A":
                from pilot.api import switch_shop

                v = switch_shop(env, body.get("version"), body["enable"], body["reason"])
            else:
                v = switch(
                    env.owner, "DEMO", body["shop"], body.get("version"), body["enable"], body["reason"]
                )
            return {"version": v}
        except Problem as e:
            raise HTTPException(e.status, e.code) from e

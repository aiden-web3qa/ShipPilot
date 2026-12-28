from datetime import timedelta
from uuid import uuid4

from psycopg.types.json import Jsonb

from core.common import Problem, digest, now, require, utc
from core.identity import scopes
from core.uow import Effect


def shops(c, x, roles=("REVIEWER", "SUPERVISOR")):
    return sorted({r["shop_id"] for r in scopes(c, x, roles)})


def case(c, rid, allowed=None, lock=True):
    r = c.execute(
        "select * from return_case where return_id=%s" + (" for update" if lock else ""), (rid,)
    ).fetchone()
    require(r and (allowed is None or r["shop_id"] in allowed), 404, "NOT_VISIBLE")
    return r


def current(r, b):
    require(r["version"] == b["case_version"], 409, "STALE_VERSION")


def move(c, r, status, **kw):
    return c.execute(
        """update return_case set status=%s,version=version+1,round_no=round_no+%s,expected_tracking=%s,latest_eval_id=null
        where return_id=%s and version=%s returning *""",
        (
            status,
            int(kw.get("reopen", False)),
            Jsonb(kw.get("tracking", r["expected_tracking"])),
            r["return_id"],
            r["version"],
        ),
    ).fetchone()


def log_action(c, x, r, action, body, ref=None, eval_id=None):
    c.execute(
        "insert into case_action values(%s,%s,%s,%s,%s,%s,%s,%s,%s,clock_timestamp())",
        (x.tenant, r["return_id"], r["version"], r["round_no"], x.actor, action, Jsonb(body), eval_id, ref),
    )


def event(data, action, r):
    return Effect(
        data,
        action,
        r["return_id"],
        r["version"],
        action,
        {"round": r["round_no"]},
        {"shop_id": r["shop_id"]},
    )


def notify(c, x, r, reason, ticket=None, station=None):
    rid = r["return_id"] if r else None
    scope = r["shop_id"] if r else None
    assignee = c.execute(
        """select actor_id from role_scope where role_code in ('SUPERVISOR','REVIEWER')
        and revoked_at is null and expires_at>clock_timestamp()
        and (%s::text is null or shop_id=%s)
        and (%s::text is null or warehouse_id=(select warehouse_id from station where station_id=%s))
        and (role_code='SUPERVISOR' or %s::text is not null)
        order by role_code,actor_id limit 1""",
        (scope, scope, station, station, scope),
    ).fetchone()
    require(assignee, 409, "NO_RESPONSIBLE_STAFF")
    due = now() + timedelta(hours=2)
    if r:
        due = min(due, r["deadline_at"] or now())
    task = str(uuid4())
    c.execute(
        """insert into assignment(tenant_id,task_id,return_id,local_ticket_id,owner_id,due_at,reason,state,version) values(%s,%s,%s,%s,%s,%s,%s,'OPEN',1)""",
        (x.tenant, task, rid, ticket, assignee["actor_id"], due, reason),
    )
    return task


def finish_work(c, x, r):
    """Close case work once. Received goods still need a disposition after cancellation."""
    c.execute(
        "update assignment set state='DONE',version=version+1 where return_id=%s and state='OPEN' and local_ticket_id is null",
        (r["return_id"],),
    )
    if r["status"] == "CANCELLED":
        # Intake, not analysis or export eligibility, determines physical custody.
        tickets = c.execute(
            "select local_ticket_id from intake where return_id=%s and voided_at is null order by local_ticket_id",
            (r["return_id"],),
        ).fetchall()
        for ticket in tickets:
            notify(c, x, r, "撤销后实物处置", ticket["local_ticket_id"])


def material(c, r):
    return c.execute(
        """select e.*,b.return_id,b.package_id,i.intake_id from evidence e
    join binding b using(tenant_id,evidence_id,mapping_version)
    left join intake i on i.evidence_id=e.evidence_id and i.return_id=b.return_id and i.voided_at is null
    where b.order_id=%s and b.ended_at is null and (b.return_id=%s or (b.return_id is null and e.manifest->>'purpose'='SHIPMENT'))
    and b.package_id in (select p.package_id from parcel_line p join return_line l using(tenant_id,package_line_id,order_id) where l.return_id=%s)
    order by e.evidence_id for share of e""",
        (r["order_id"], r["return_id"], r["return_id"]),
    ).fetchall()


def detail(c, r):
    from core.returns.open import shape

    data = shape(r)
    rows = c.execute(
        """select i.intake_id,s.inspect_id from intake i left join inspection s on s.intake_id=i.intake_id and s.status='MANUAL'
      where i.return_id=%s and i.voided_at is null order by i.received_at,i.intake_id""",
        (r["return_id"],),
    ).fetchall()
    data.update(
        active_receipts=[str(a["intake_id"]) for a in rows],
        inspection_ids=[str(a["inspect_id"]) for a in rows if a["inspect_id"]],
    )
    if r["latest_eval_id"]:
        item = c.execute(
            "select result,input_snapshot from evaluation where eval_id=%s and return_id=%s",
            (r["latest_eval_id"], r["return_id"]),
        ).fetchone()
        if item and item["result"]["is_shadow_mode"] is False:
            data["latest_eval"] = item["result"]
            data["missing_items"] = sorted(set(data["missing_items"] + item["input_snapshot"]["missing"]))
    return data


def page(c, x, kind, params, access, build):
    scope = digest([kind, x.tenant, x.actor, access, params.get("status"), params.get("state")])
    try:
        n = int(params.get("limit", 30))
        require(1 <= n <= 100, 422, "LIMIT")
        start = 0
        if params.get("cursor"):
            from uuid import UUID

            tok, pos = params["cursor"].split(".")
            start = int(pos)
            old = c.execute(
                "select * from return_page where cursor_id=%s and scope_hash=%s and as_of>clock_timestamp()-interval '15 minutes'",
                (UUID(tok), scope),
            ).fetchone()
            require(old and 0 < start < len(old["payload"]), 409, "STALE_CURSOR")
            rows = old["payload"]
            at = old["as_of"]
            water = old["watermark"]
        else:
            tok = str(uuid4())
            water = str(c.execute("select coalesce(max(stream_seq),0) w from outbox").fetchone()["w"])
            at = now()
            rows = build()
            if len(rows) > n:
                c.execute(
                    "insert into return_page values(%s,%s,%s,%s,%s,%s)",
                    (x.tenant, tok, scope, water, at, Jsonb(rows)),
                )
    except (TypeError, ValueError) as err:
        raise Problem(422, "BAD_CURSOR") from err
    return dict(
        items=rows[start : start + n],
        next_cursor=tok + "." + str(start + n) if start + n < len(rows) else None,
        as_of=utc(at),
        resume_cursor=water,
    )

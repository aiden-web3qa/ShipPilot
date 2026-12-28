"""Optional append-only analysis history. Commands and outcomes share the normal backup boundary."""

import hashlib
from datetime import timedelta

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from core.common import digest, require, utc
from core.db import ROOT
from pilot import trade_schema

TABLES = ("advice_config", "advice_event")
SCRIPT = "7fd01427f153f20955a3a299c017b55ec48d5696c1b0212a4608efe2b6daa5b0"


def exists(c):
    return c.execute("select to_regnamespace('ship_advice') is not null").fetchone()[0]


def create(c, *, blank=False):
    sql = (ROOT / "db/advice/001.sql").read_text("utf8")
    if hashlib.sha256(sql.encode()).hexdigest() != SCRIPT:
        raise RuntimeError("AI_MIGRATION_CHANGED")
    c.execute(sql)
    if not blank:
        c.execute(
            "insert into ship_advice.advice_config values (1,%s,%s)",
            (SCRIPT, trade_schema.layout(c, "ship_advice")),
        )


def clock(c):
    return c.execute("select date_trunc('milliseconds',clock_timestamp())").fetchone()[0]


def used(c):
    if not exists(c):
        return 0
    return c.execute("""select count(*) from ship_advice.advice_event
      where action='start' and body->>'mode'='CLOUD'
        and at >= date_trunc('day',clock_timestamp(),'Asia/Shanghai')""").fetchone()[0]


def append(c, scope, events, job, cmd, actor, op, body):
    if op == "finish":
        # Time spent waiting for the job lock counts against its allowance.
        require(
            c.execute(
                "select 1 from ship_advice.advice_event where job=%s and action='start' for update", (job,)
            ).fetchone(),
            409,
            "AI_INTEGRITY",
        )
    at = clock(c)
    if op == "start":
        body["deadline"] = utc(at + timedelta(seconds=5))
        if body.get("hosted"):
            body["send_by"] = body["deadline"]
            body["deadline"] = utc(at + timedelta(seconds=95))
    if op == "finish":
        start = next(e for e in events if e["job"] == job)
        body["late"] = utc(at) >= start["body"]["deadline"]
    row = dict(
        source=scope[0],
        oid=scope[1],
        cid=scope[2],
        seq=len(events) + 1,
        job=job,
        command=cmd,
        actor=actor,
        action=op,
        at=utc(at),
        body=body,
        parent=events[-1]["checksum"] if events else "",
    )
    row["checksum"] = digest(row)
    c.execute(
        """insert into ship_advice.advice_event
      (source,oid,cid,seq,job,command,actor,action,at,body,parent,checksum)
      values (%(source)s,%(oid)s,%(cid)s,%(seq)s,%(job)s,%(command)s,%(actor)s,%(action)s,%(at)s,%(body)s,%(parent)s,%(checksum)s)""",
        {**row, "body": Jsonb(body)},
    )
    events.append(row)
    return row


def entries(c, scope):
    if not exists(c):
        return []
    with c.cursor(row_factory=dict_row) as cur:
        events = cur.execute(
            """select * from ship_advice.advice_event
            where source=%s and oid=%s and cid=%s order by seq""",
            scope,
        ).fetchall()
    prev = ""
    steps = {}
    for n, e in enumerate(events, 1):
        e.update(at=utc(e["at"]), command=str(e["command"]), job=str(e["job"]))
        check = e.pop("checksum")
        require(e["parent"] == prev and e["seq"] == n and digest(e) == check, 409, "AI_INTEGRITY")
        e["checksum"] = prev = check
        cur = steps.setdefault(e["job"], set())
        op = e["action"]
        require(
            (op == "start" and not cur and e["job"] == e["command"])
            or (op in ("finish", "cancel") and cur == {"start"})
            or (op == "feedback" and cur == {"start", "finish"}),
            409,
            "AI_INTEGRITY",
        )
        cur.add(op)
    return events


def reconcile(c):
    try:
        if c.execute("select * from ship_advice.advice_config").fetchall() != [
            (1, SCRIPT, trade_schema.layout(c, "ship_advice"))
        ]:
            raise ValueError("layout")
        for scope in c.execute("select distinct source,oid,cid from ship_advice.advice_event").fetchall():
            source, oid, cid = scope
            if source == "SIM":
                bound = c.execute(
                    "select 1 from ship_trade.trade_case where id=%s and oid=%s", (int(cid), int(oid))
                ).fetchone()
            else:
                bound = c.execute(
                    """select 1 from ship_p1.return_case where tenant_id='DEMO'
                    and shop_id='SHOP-A' and order_id=%s and return_id=%s""",
                    (oid, cid),
                ).fetchone()
            if not bound:
                raise ValueError("case")
            entries(c, scope)
    except Exception as exc:
        raise RuntimeError("AI_RECONCILE") from exc

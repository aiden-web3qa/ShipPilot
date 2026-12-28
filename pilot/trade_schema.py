"""Optional WH1 rehearsal schema on the same PostgreSQL connection as the 1.2 ledger."""

import hashlib
import json

from core.db import ROOT

SCRIPT = "afc71f66148fafb2376de6e8b8c1f999e391104eff09b763ead42d3f648e7083"
TABLES = tuple(
    "trade_" + t for t in "config shop sku buyer staff order line shipment case intake event".split()
)


def exists(c):
    return c.execute("select to_regnamespace('ship_trade') is not null").fetchone()[0]


def create(c):
    text = (ROOT / "db/trade/001.sql").read_text("utf8")
    if hashlib.sha256(text.encode()).hexdigest() != SCRIPT:
        raise RuntimeError("TRADE_MIGRATION_CHANGED")
    c.execute(text)
    c.execute("set local search_path=ship_p1,pg_catalog")


def layout(c, namespace="ship_trade"):
    if namespace not in ("ship_trade", "ship_dossier", "ship_advice", "ship_samples"):
        raise ValueError("SCHEMA")
    queries = [
        """select nspowner::regrole::text,nspacl::text from pg_namespace where nspname='ship_trade'""",
        """select relname,relkind,relrowsecurity,relacl::text,relowner::regrole::text from pg_class
             where relnamespace='ship_trade'::regnamespace order by relname""",
        """select r.relname,a.attname,a.attnum,format_type(a.atttypid,a.atttypmod),a.attnotnull,
             a.attacl::text,pg_get_expr(d.adbin,d.adrelid)
             from pg_attribute a join pg_class r on r.oid=a.attrelid
             left join pg_attrdef d on d.adrelid=a.attrelid and d.adnum=a.attnum
             where r.relnamespace='ship_trade'::regnamespace and a.attnum>0 and not a.attisdropped
             order by 1,3""",
        """select conname,convalidated,pg_get_constraintdef(oid) from pg_constraint
             where connamespace='ship_trade'::regnamespace order by 1,3""",
        "select indexname,indexdef from pg_indexes where schemaname='ship_trade' order by 1",
        """select r.relname,t.tgenabled,t.tgisinternal,count(*) from pg_trigger t
             join pg_class r on r.oid=t.tgrelid where r.relnamespace='ship_trade'::regnamespace
             group by 1,2,3 order by 1,2,3""",
    ]
    data = [c.execute(s.replace("ship_trade", namespace)).fetchall() for s in queries]
    return hashlib.sha256(json.dumps(data, default=str).encode()).hexdigest()


def check(c):
    row = c.execute("select version,script,layout from ship_trade.trade_config").fetchall()
    if row != [(1, SCRIPT, layout(c))]:
        raise RuntimeError("TRADE_SCHEMA_DRIFT")


def reconcile(c):
    check(c)
    # Cross-table totals are checked before creating a backup and after COPY.
    mismatch = c.execute("""
        with lines as (
         select l.oid, sum(l.quantity*s.cents) cents, sum(l.quantity*s.grams) grams
         from ship_trade.trade_line l join ship_trade.trade_sku s on s.id=l.sku group by l.oid
        ), claims as (
         select oid,sum(cents) cents from ship_trade.trade_case group by oid
        )
        select 1 from ship_trade.trade_order o left join lines l on l.oid=o.id
        left join ship_trade.trade_shipment p on p.oid=o.id left join claims a on a.oid=o.id
        where l.cents is distinct from o.cents or a.cents>o.cents or p.net<>l.grams
          or (p.oid is null)<>(o.state='WAIT') or (p.signed is not null)<>(o.state='SIGNED')
          or p.sent<o.ordered or (o.state<>'SIGNED' and a.oid is not null)
        union all
        select 1 from ship_trade.trade_case a join ship_trade.trade_shipment s using(oid)
         left join ship_trade.trade_intake i on i.cid=a.id
         where s.signed>a.opened or a.opened>i.arrived or a.reviewed<i.arrived
           or (i.cid is not null)<>(a.kind='RETURN' and a.state<>'OPEN')
        limit 1
        """).fetchone()
    if mismatch:
        raise RuntimeError("TRADE_RECONCILE")

"""Atomic commands on the synthetic WH1 ledger. Never issue a platform transaction."""

import re
from datetime import date, timedelta, timezone

from psycopg.types.json import Jsonb

from core.common import digest, now, require
from core.db import ROOT
from pilot import trade_schema
from pilot.persist_check import idle
from pilot.switch_policy import enforce

RIGHTS = {
    "generate": {"manage"},
    "create": {"manage", "service"},
    "dispatch": {"shipping", "manage"},
    "sign": {"shipping", "manage"},
    "claim": {"service", "manage"},
    "receive": {"returns", "manage"},
    "review": {"risk", "manage"},
}
SCENARIOS = ("SHORT", "SWAP", "BRUISE", "ONLY", "REPEAT", "SHADOW", "PARTIAL", "MIXED")
PHYSICAL = {"SHORT", "SWAP", "BRUISE", "MIXED"}
SHANGHAI = timezone(timedelta(hours=8))


def valid(ok):
    require(ok, 422, "ORDER_FIELDS")


def integer(value, low=1, high=99999999):
    valid(type(value) is int and low <= value <= high)
    return value


def generate(c, seed, end_day, volume=100000):
    integer(seed, 1, 999999)
    valid(type(volume) is int and volume in (1000, 100000))
    valid(isinstance(end_day, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", end_day))
    try:
        day = date.fromisoformat(end_day)
    except ValueError:
        valid(False)
    # Complete days only. Future events would make subsequent manual claims ambiguous.
    valid(date(2020, 1, 1) <= day < now().astimezone(SHANGHAI).date())
    trade_schema.create(c)
    c.execute(
        "insert into ship_trade.trade_config values (1,%s,%s,%s,%s,%s)",
        (trade_schema.SCRIPT, trade_schema.layout(c), seed, day, volume),
    )
    c.execute((ROOT / "db/trade/generate.sql").read_text("utf8"))
    c.execute("set local search_path=ship_p1,pg_catalog")
    trade_schema.reconcile(c)
    c.execute("set local search_path=ship_trade,pg_catalog")
    stats = c.execute("""select (select count(*) from trade_order),(select count(*) from trade_case),
        (select count(*) from trade_buyer),(select count(*) from trade_sku),
        (select count(*) from trade_shop),(select count(*) from trade_staff),
        (select count(distinct ordered::date) from trade_order)""").fetchone()
    require(stats == (volume, volume // 10, volume * 3 // 10, 200, 5, 30, 180), 409, "ORDER_COUNTS")
    return dict(volume=volume, seed=seed, end_day=end_day)


def create_order(c, b):
    valid(
        set(b) == {"shop", "buyer", "lines"} and isinstance(b["lines"], list) and 1 <= len(b["lines"]) <= 8
    )
    shop = integer(b["shop"], 1, 5)
    buyer = integer(b["buyer"], 1, 30000)
    valid(c.execute("select 1 from trade_buyer where id=%s", (buyer,)).fetchone())
    lines = {}
    for line in b["lines"]:
        valid(isinstance(line, dict) and set(line) == {"sku", "quantity"})
        sku = integer(line["sku"], 1, 200)
        valid(sku not in lines)
        lines[sku] = integer(line["quantity"], 1, 20)
    prices = dict(c.execute("select id,cents from trade_sku where id=any(%s)", (list(lines),)).fetchall())
    valid(len(prices) == len(lines))
    total = sum(prices[i] * n for i, n in lines.items())
    oid = c.execute(
        """insert into trade_order(id,shop,buyer,ordered,cents,state,manual)
        select coalesce(max(id),0)+1,%s,%s,clock_timestamp(),%s,'WAIT',true from trade_order returning id""",
        (shop, buyer, total),
    ).fetchone()[0]
    for sku, qty in lines.items():
        c.execute(
            """insert into trade_line values(%s,%s,%s,%s||to_char(current_date,'YYMM'))""",
            (oid, sku, qty, f"B{sku:03d}-"),
        )
    return dict(oid=oid, revision=1)


def advance(c, op, b):
    oid = integer(b.pop("oid", None))
    rev = integer(b.pop("revision", None))
    order = c.execute(
        "select state,revision,cents,buyer from trade_order where id=%s for update", (oid,)
    ).fetchone()
    require(order, 404, "ORDER_MISSING")
    state, actual, amount, buyer = order
    require(rev == actual, 409, "ORDER_CHANGED")
    cid = None
    if op == "dispatch":
        valid(not b)
        require(state == "WAIT", 409, "ORDER_STATE")
        c.execute(
            """insert into trade_shipment
            select %s,1+mod(%s,6),case when bool_or(chilled) then '模拟冷链' else '模拟速运' end,
            %s,clock_timestamp(),null,sum(quantity*grams),200,
            case when bool_or(chilled) then 300 else 0 end
            from trade_line join trade_sku on id=sku where oid=%s""",
            (oid, oid, f"SIM-S{oid:08d}", oid),
        )
        state = "SHIPPED"
    elif op == "sign":
        valid(not b)
        require(state == "SHIPPED", 409, "ORDER_STATE")
        c.execute("update trade_shipment set signed=clock_timestamp() where oid=%s", (oid,))
        state = "SIGNED"
    elif op == "claim":
        require(state == "SIGNED", 409, "ORDER_STATE")
        valid(set(b) == {"scenario", "cents"} and b["scenario"] in SCENARIOS)
        reason = b["scenario"]
        requested = integer(b["cents"])
        previous, physical = c.execute(
            """select coalesce(sum(cents),0),count(*) filter(where kind='RETURN')
            from trade_case where oid=%s""",
            (oid,),
        ).fetchone()
        require(requested + previous <= amount, 409, "ORDER_AMOUNT")
        if reason == "PARTIAL":
            require(requested < amount, 409, "ORDER_AMOUNT")
        if reason == "REPEAT":
            require(
                c.execute(
                    """select 1 from trade_case a join trade_order o on a.oid=o.id
                where o.buyer=%s and a.oid<>%s limit 1""",
                    (buyer, oid),
                ).fetchone(),
                409,
                "ORDER_HISTORY",
            )
        kind = "RETURN" if reason in PHYSICAL else "REFUND"
        require(not physical or kind != "RETURN", 409, "ORDER_RETURN_EXISTS")
        cid = c.execute(
            """insert into trade_case(id,oid,staff,opened,cents,kind,scenario,state)
              select coalesce(max(id),0)+1,%s,13+mod(%s,6),clock_timestamp(),%s,%s,%s,'OPEN'
              from trade_case returning id""",
            (oid, oid, requested, kind, reason),
        ).fetchone()[0]
    else:
        cid = integer(b.pop("cid", None))
        case = c.execute(
            "select kind,state from trade_case where id=%s and oid=%s for update", (cid, oid)
        ).fetchone()
        require(case, 404, "ORDER_CASE_MISSING")
        kind, progress = case
        if op == "receive":
            require(case == ("RETURN", "OPEN"), 409, "ORDER_STATE")
            valid(
                set(b) == {"gross", "wrap", "other", "condition"}
                and b["condition"] in ("完好", "压伤", "疑似换品", "缺件", "夹杂物", "待核实")
            )
            gross = integer(b["gross"], 1, 2000000)
            wrap = integer(b["wrap"], 1, gross)
            other = integer(b["other"], 0, gross - wrap)
            c.execute(
                """insert into trade_intake values(%s,7+mod(%s,6),%s,clock_timestamp(),%s,%s,%s,%s)""",
                (cid, cid, f"SIM-R{cid:08d}", gross - wrap - other, wrap, other, b["condition"]),
            )
            c.execute("update trade_case set state='RECEIVED' where id=%s", (cid,))
        else:
            valid(op == "review" and not b)
            require(progress == ("RECEIVED" if kind == "RETURN" else "OPEN"), 409, "ORDER_STATE")
            c.execute(
                """update trade_case set state='REVIEWED',reviewer=19+mod(id,6),
                      reviewed=clock_timestamp() where id=%s""",
                (cid,),
            )
    c.execute("update trade_order set revision=revision+1,state=%s where id=%s", (state, oid))
    return dict(oid=oid, revision=rev + 1, cid=cid)


def command(c, repo, user, cmd, data):
    actor = user["username"]
    op = data.get("action")
    valid(isinstance(op, str) and op in RIGHTS)
    require(RIGHTS[op].intersection(user["permissions"]), 403, "ORDER_DENIED")
    valid(
        isinstance(cmd, str)
        and re.fullmatch("[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}", cmd)
    )
    valid(cmd == data.get("command_id"))
    request_hash = digest(data)
    body = {k: v for k, v in data.items() if k not in {"action", "command_id"}}
    c.execute("select pg_advisory_xact_lock(580223,130)")
    ready = trade_schema.exists(c)
    if ready:
        c.execute("set local search_path=ship_trade,pg_catalog")
        previous = c.execute(
            "select actor,digest,result from trade_event where command=%s", (cmd,)
        ).fetchone()
        if previous:
            require((actor, request_hash) == previous[:2], 409, "ORDER_CONFLICT")
            return dict(previous[2], replayed=True)
    require(not repo.data.get("protection"), 409, "RECONCILIATION_HOLD")
    enforce(repo, None, "/v1/orders/events", "POST", op)
    require(not repo.data.get("switching", {}).get("paused"), 409, "SWITCH_PAUSED")
    if op == "generate":
        valid(set(body) == {"seed", "end_day"})
        require(not ready, 409, "ORDER_EXISTS")
        idle(repo.env)
        result = generate(c, **body)
    else:
        require(ready, 409, "ORDER_EMPTY")
        if op in ("review", "dispatch", "receive"):
            from pilot import dossier_store
            from pilot.dossier_book import JOBS, leg

            if dossier_store.exists(c):
                events = dossier_store.history(c, "SIM", str(integer(body.get("oid"))))
                ref = "" if op == "dispatch" else str(integer(body.get("cid")))
                active = leg(events, ref)
                if op == "review":
                    require(
                        not any(e and e["action"] != "release" for e in (leg(events, ""), active))
                        and not any(e["cid"] == ref and e["action"] not in JOBS for e in events),
                        409,
                        "DOSSIER_REQUIRED",
                    )
                elif active:
                    require(active["action"] != "prepare", 409, "DOSSIER_REQUIRED")
        result = create_order(c, body) if op == "create" else advance(c, op, body)
    c.execute(
        """insert into trade_event(command,actor,digest,action,oid,cid,result)
              values(%s,%s,%s,%s,%s,%s,%s)""",
        (cmd, actor, request_hash, op, result.get("oid"), result.get("cid"), Jsonb(result)),
    )
    # The gateway holds the same write barrier used for backup, recovery and role changes.
    # A failed control-state write aborts the entire PostgreSQL transaction.
    repo.change()
    return dict(result, replayed=False)

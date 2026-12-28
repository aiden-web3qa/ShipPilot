"""Authenticated WH1 order center. The desktop gateway serializes writes with backups."""

import json
from datetime import date, datetime

import psycopg

from core.common import Problem, require
from pilot import trade_read, trade_schema
from pilot.trade_write import SHANGHAI, command, valid


def iso(value):
    if isinstance(value, datetime):
        return value.astimezone(SHANGHAI).isoformat(timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError("Invalid field")


def handle(repo, req, user, data):
    rights = set(user["permissions"])
    require(
        user.get("tenant") == "DEMO"
        and user.get("shop") == "SHOP-A"
        and user.get("warehouse") == "WH1"
        and not getattr(repo, "node_station", None)
        and rights.intersection({"manage", "shipping", "returns", "service", "risk"}),
        403,
        "ORDER_DENIED",
    )
    money = bool(rights.intersection({"manage", "service", "risk"}))
    manager = "manage" in rights
    path = req.url.path
    query = dict(req.query_params)
    post = req.method == "POST"
    require(
        (post and path == "/orders/actions")
        or (req.method == "GET" and path in ("/orders/summary", "/orders/list", "/orders/detail")),
        403,
        "ORDER_DENIED",
    )
    try:
        with psycopg.connect(repo.env.owner) as c:
            if not post:
                c.execute("set transaction isolation level repeatable read,read only")
            c.execute("set local timezone='Asia/Shanghai'")
            c.execute("set local lock_timeout='5s'")
            c.execute("set local statement_timeout='120s'")
            if post:
                valid(not query and len(req.headers.getlist("idempotency-key")) == 1)
                result = command(c, repo, user, req.headers["idempotency-key"], data)
            else:
                c.execute("set local search_path=ship_trade,pg_catalog")
                if path == "/orders/summary":
                    valid(not query)
                    result = trade_read.summary(c, money, manager)
                elif query.get("source") == "DESK":
                    result = trade_read.existing(c, query, path == "/orders/detail")
                else:
                    valid(query.get("source") == "SIM")
                    require(trade_schema.exists(c), 409, "ORDER_EMPTY")
                    if path == "/orders/list":
                        result = trade_read.listing(c, query, money)
                    else:
                        valid(set(query) == {"source", "id"})
                        result = trade_read.detail(c, trade_read.number(query["id"]), money, manager)
            return json.loads(json.dumps(dict(result, simulated=True, production_open=False), default=iso))
    except (ValueError, TypeError, OverflowError) as exc:
        raise Problem(422, "ORDER_FIELDS") from exc
    except (psycopg.Error, RuntimeError, OSError) as exc:
        raise Problem(409, "ORDER_STORAGE") from exc

"""Authenticated order evidence. No direct access by file path or central attempt UUID."""

import io
import re
import sqlite3

import psycopg
from starlette.responses import Response

from core.common import Problem, require
from pilot import dossier_store as store
from pilot.chain_api import PREVIEWS
from pilot.chain_queue import enabled
from pilot.dossier_actions import command
from pilot.dossier_book import RETURN, SHIP, STAFF, context, inspect_case, leg, present
from pilot.identity import reply
from pilot.trade_write import valid


def download(c, repo, params, rights, order, events):
    require(
        enabled(repo, "central") and "exports" not in repo.data.get("switching", {}).get("paused", ()),
        409,
        "DOSSIER_HOLD",
    )
    valid(re.fullmatch("[1-9][0-9]{0,7}", params["version"]))
    n = int(params["version"])
    require(n <= len(events), 404, "DOSSIER_FILE")
    event = events[n - 1]
    cid, op = event["cid"], event["action"]
    name = params["name"]
    original = PREVIEWS.get(name, name)
    if op == "export":
        require({"manage", "approve"} <= rights, 403, "DOSSIER_DENIED")
        case = next((a for a in order["cases"] if str(a["id"]) == cid), None)
        info = case and inspect_case(order, case, events)
        require(
            info and info["stage"] == "APPROVED" and info["last"]["version"] < n, 409, "DOSSIER_WITHDRAWN"
        )
    elif op == "seal":
        own = "returns" if cid else "shipping"
        require(
            own in rights or "manage" in rights or ("originals" in rights and rights & STAFF),
            403,
            "DOSSIER_DENIED",
        )
        require(enabled(repo, RETURN if cid else SHIP) and leg(events, cid) == event, 409, "DOSSIER_HOLD")
    else:
        require(op == "submit" and rights & STAFF, 403, "DOSSIER_DENIED")
    items = store.checked_files(c, event)
    require(original in items, 404, "DOSSIER_FILE")
    data = items[original]
    if name in PREVIEWS:
        from pilot.rc_review import _preview

        data = _preview(io.BytesIO(data))
    ext = name.rsplit(".", 1)[-1]
    mime = {
        "mp4": "video/mp4",
        "ts": "video/mp2t",
        "png": "image/png",
        "json": "application/json",
        "zip": "application/zip",
    }[ext]
    action = "inline" if ext in ("mp4", "png") else "attachment"
    return Response(
        data,
        media_type=mime,
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": f'{action}; filename="wh1-{n}-{name.replace("/", "-")}"',
            "Content-Security-Policy": "default-src 'none'",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
        },
    )


def handle(repo, req, user, data):
    rights = set(user["permissions"])
    require(
        user.get("tenant") == "DEMO"
        and user.get("shop") == "SHOP-A"
        and user.get("warehouse") == "WH1"
        and not getattr(repo, "node_station", None)
        and rights & (STAFF | {"shipping", "returns"}),
        403,
        "DOSSIER_DENIED",
    )
    path = req.url.path
    require(
        (req.method, path)
        in (("GET", "/dossier/state"), ("POST", "/dossier/actions"), ("GET", "/dossier/file")),
        404,
        "DOSSIER_MISSING",
    )
    params = dict(req.query_params)
    try:
        with psycopg.connect(repo.env.owner) as c:
            if req.method == "GET":
                c.execute("set transaction isolation level repeatable read, read only")
            c.execute("set local timezone='Asia/Shanghai'")
            c.execute("set local lock_timeout='5s'")
            c.execute("set local statement_timeout='90s'")
            if req.method == "POST":
                valid(not params and len(req.headers.getlist("idempotency-key")) == 1)
                result = command(c, repo, user, data, req.headers["idempotency-key"])
                return reply(dict(result, simulated=True, production_open=False))
            file = path == "/dossier/file"
            valid(set(params) == ({"source", "oid", "version", "name"} if file else {"source", "oid"}))
            scope = params["source"], params["oid"]
            order, events = context(c, scope)
            if file:
                return download(c, repo, params, rights, order, events)
            return reply(present(order, events, rights, scope))
    except (ValueError, TypeError, OverflowError) as exc:
        raise Problem(422, "ORDER_FIELDS") from exc
    except (OSError, RuntimeError, KeyError, psycopg.Error, sqlite3.Error) as exc:
        raise Problem(409, "DOSSIER_STORAGE") from exc

"""Pilot-only role inbox. Handoffs never change a return, release evidence or decide a claim."""

import json
import sqlite3
from contextlib import contextmanager
from uuid import uuid4

from fastapi import Request

from core.common import digest, now, require, utc
from core.identity import station_auth
from phase3.access import scope

# A role grant by itself does not choose a desk in this multi-user simulation.
ACTORS = {
    "shipping": ("picker", "PACKER", "ST-03"),
    "returns": ("receiver", "RECEIVER", "RC-02"),
    "service": ("reviewer", "REVIEWER", ""),
    "risk": ("inspector", "REVIEWER", ""),
    "manage": ("lead", "SUPERVISOR", ""),
}
CLOSED = ("CANCELLED", "CLOSED")
TOPICS = {
    "shipping": {"service": "核对原单", "manage": "核查发货异常"},
    "service": {"returns": "核对收件与验货", "risk": "复核争议", "manage": "协助处理售后"},
    "returns": {"service": "核对收件结果", "risk": "复核退件差异", "manage": "核查退件异常"},
    "risk": {"service": "跟进补证", "returns": "复查退件", "manage": "主管复核"},
    "manage": {"service": "跟进售后", "risk": "核查风险", "returns": "核查交接"},
}


@contextmanager
def database(env, readonly=False):
    path = env.root / "handoff.sqlite3"
    if readonly:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=8)
    elif getattr(env, "edge_ready", False):
        db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=10)
    else:
        db = sqlite3.connect(path, timeout=8)
    try:
        db.row_factory = sqlite3.Row
        if readonly:
            db.execute("pragma query_only=on")
        elif getattr(env, "persistent", False):
            db.execute("pragma journal_mode=wal")
            db.execute("pragma synchronous=full")
            db.execute("pragma foreign_keys=on")
        with db:
            db.execute("begin" if readonly else "begin immediate")
            yield db
    finally:
        db.close()


@contextmanager
def access(env, request, desk, write=False):
    require(isinstance(desk, str) and desk in ACTORS, 422, "DESK")
    actor, role, site = ACTORS[desk]
    with scope(env, request, (role,), write=write) as (c, x, idem):
        if hasattr(env, "accounts"):
            actor = request.state.principal["username"]
            require(desk in request.state.principal["permissions"], 403, "WRONG_DESK")
        require(x.actor == actor, 403, "WRONG_DESK")
        if site:
            station_auth(c, x, dict(station_id=site))
        yield c, x, idem


def subjects(c, orders, exact=None, query="", offset=0, inspection=False):
    if orders:
        sql = """select order_id as ref,source_version as revision,'ORDER' as kind,
            'ORDER' as status from sale_order where shop_id='SHOP-A'"""
        field = "order_id"
    else:
        sql = """select return_id as ref, version as revision, kind, status
            from return_case where shop_id='SHOP-A'"""
        field = "return_id"
    if exact is not None:
        row = c.execute(sql + f" and {field}=%s for share", (exact,)).fetchone()
        require(row, 404, "NOT_VISIBLE")
        return row
    sql += f" and strpos(lower({field}),lower(%s))>0"
    if not orders:
        sql += " and status not in ('CLOSED','CANCELLED')"
        if inspection:
            sql += " and kind!='REFUND_ONLY'"
    return c.execute(sql + f" order by {field} limit 21 offset %s", (query, offset)).fetchall()


def options(desk, row):
    return {
        k: v
        for k, v in TOPICS[desk].items()
        if not ((k == "returns" or desk == "returns") and row["kind"] == "REFUND_ONLY")
    }


def send(c, db, desk, b, actor):
    require(
        set(b) == {"action", "desk", "target", "ref", "revision"}
        and isinstance(b["ref"], str)
        and 0 < len(b["ref"]) <= 160
        and chr(0) not in b["ref"]
        and isinstance(b["target"], str)
        and type(b["revision"]) is int,
        422,
        "FIELDS",
    )
    row = subjects(c, desk == "shipping", b["ref"])
    require(row["status"] not in CLOSED and row["revision"] == b["revision"], 409, "STALE_SUBJECT")
    dest = b["target"]
    choices = options(desk, row)
    require(dest in choices, 422, "TARGET")
    old = db.execute(
        """select id from slip where sender=? and target=? and ref=?
                  and revision=? and received is null""",
        (desk, dest, b["ref"], row["revision"]),
    ).fetchone()
    if old:
        return dict(id=old["id"], state="PENDING")
    sid = str(uuid4())
    db.execute(
        "insert into slip values(?,?,?,?,?,?,?,?,?,null,null,'PENDING')",
        (sid, desk, dest, actor, choices[dest], b["ref"], row["kind"], row["revision"], utc(now())),
    )
    return dict(id=sid, state="PENDING")


def receive(c, db, desk, b, actor):
    require(set(b) == {"action", "desk", "id"} and isinstance(b["id"], str), 422, "FIELDS")
    slip = db.execute("select * from slip where id=? and target=?", (b["id"], desk)).fetchone()
    require(slip, 404, "NOT_VISIBLE")
    require(slip["received"] is None, 409, "ALREADY_RECEIVED")
    row = subjects(c, slip["kind"] == "ORDER", slip["ref"])
    # Obsolete slips stay in the trail. Never silently acknowledge a later revision.
    state = "OUTDATED" if row["revision"] != slip["revision"] or row["status"] in CLOSED else "RECEIVED"
    db.execute(
        "update slip set received=?,receiver=?,state=? where id=?", (utc(now()), actor, state, b["id"])
    )
    return dict(id=b["id"], state=state)


def record(db, sid, actor):
    row = db.execute("select * from slip where id=?", (sid,)).fetchone()
    previous = db.execute(
        "select sha from slip_history where id=? order by seq desc limit 1", (sid,)
    ).fetchone()
    if previous and row["state"] == "PENDING":
        return
    seq = 2 if previous else 1
    proof = digest([sid, seq, actor, previous[0] if previous else None, dict(row)])
    db.execute("insert into slip_history values(?,?,?,?)", (sid, seq, actor, proof))


def install(env):
    with database(env) as db:
        db.execute("""create table if not exists slip(id text primary key,sender text,target text,actor text,
           topic text,ref text,kind text,revision integer,sent text,received text,receiver text,state text)""")
        db.execute("create index if not exists inbox on slip(target,received,sent)")
        db.execute("""create table if not exists slip_history(id text references slip(id),seq integer,
                    actor text not null,sha text not null,primary key(id,seq))""")
        db.execute(
            "create table if not exists command(actor text,idem text,fp text,result text,primary key(actor,idem))"
        )

    @env.app.get("/workbench/handoffs")
    def inbox(
        request: Request,
        desk: str,
        offset: int = 0,
        q: str = "",
        page: int = 0,
        box: str = "incoming",
        brief: bool = False,
        ref_filter: str = "",
    ):
        require(
            0 <= offset <= 100000
            and 0 <= page <= 100000
            and len(ref_filter) <= 160
            and chr(0) not in ref_filter
            and len(q) <= 160
            and chr(0) not in q
            and box in ("incoming", "sent", "history"),
            422,
            "FILTER",
        )
        with access(env, request, desk) as (c, _, _), database(env, readonly=True) as db:
            count = db.execute(
                "select count(*) from slip where target=? and received is null", (desk,)
            ).fetchone()[0]
            if brief:
                return dict(desk=desk, pending=count, simulated=True)
            where = {
                "incoming": "target=? and received is null",
                "history": "target=? and received is not null",
                "sent": "sender=?",
            }[box]
            args = [desk]
            if ref_filter:
                where += " and instr(lower(ref),lower(?))>0"
                args.append(ref_filter)
            sort = "received" if box == "history" else "sent"
            slips = db.execute(
                f"select * from slip where {where} order by {sort} desc,rowid desc limit 21 offset ?",
                (*args, page * 20),
            ).fetchall()
            rows = subjects(c, desk == "shipping", query=q, offset=offset, inspection=desk == "returns")
            return dict(
                desk=desk,
                pending=count,
                items=[dict(r) for r in slips[:20]],
                more=len(slips) > 20,
                subjects=[dict(r, options=options(desk, r)) for r in rows[:20] if options(desk, r)],
                next_offset=offset + 20 if len(rows) > 20 else None,
                simulated=True,
            )

    @env.app.post("/workbench/handoffs")
    def change(request: Request, b: dict):
        desk = b.get("desk")
        with access(env, request, desk, True) as (c, x, idem), database(env) as db:
            require(b.get("action") in ("SEND", "RECEIVE"), 422, "ACTION")
            try:
                fp = digest(b)
            except (TypeError, ValueError, OverflowError, RecursionError) as e:
                from core.common import Problem

                raise Problem(422, "FIELDS") from e
            replay = db.execute(
                "select * from command where actor=? and idem=?", (x.actor, idem)
            ).fetchone()
            if replay:
                require(replay["fp"] == fp, 409, "IDEMPOTENCY_CONFLICT")
                return json.loads(replay["result"])
            result = (send if b["action"] == "SEND" else receive)(c, db, desk, b, x.actor)
            record(db, result["id"], x.actor)
            db.execute("insert into command values(?,?,?,?)", (x.actor, idem, fp, json.dumps(result)))
            return result

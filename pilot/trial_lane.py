"""H08. Read the existing scoped order stream and atomically charge accepted scans."""

import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta

import psycopg

from core import orders
from core.common import Problem, digest, now, require
from core.db import isolated

ROLES = {"ST-03": ("SHIPMENT", "PACKER"), "RC-02": ("RETURN", "RECEIVER")}


@contextmanager
def _server(env):
    try:
        with isolated(env.dsns["api"], "DEMO", "ship_api") as c:
            yield c
    except psycopg.Error as exc:
        raise Problem(409, "TRIAL_UNAVAILABLE") from exc


@contextmanager
def _reader(env):
    # Status is also read from the admission callback while edge.commands
    # owns BEGIN IMMEDIATE. A competing write transaction would self-deadlock.
    try:
        uri = env.edge.resolve(strict=True).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as c:
            c.execute("pragma query_only=on")
            yield c
    except (OSError, sqlite3.Error) as exc:
        raise Problem(409, "TRIAL_UNAVAILABLE") from exc


def catalog(env):
    with _server(env) as c:
        found = c.execute(
            """select order_id from sale_order where tenant_id='DEMO' and shop_id='SHOP-A'
               order by event_at desc,order_id limit 200"""
        )
        return [row["order_id"] for row in found]


def check_orders(env, batch):
    ids = batch["orders"]
    require(
        isinstance(ids, list)
        and ids
        and all(isinstance(i, str) and i.strip() and i.isprintable() and len(i) <= 256 for i in ids)
        and len(ids) == len(set(ids)),
        422,
        "TRIAL_ORDERS",
    )
    with _server(env) as c:
        row = c.execute(
            """select count(*) as n from sale_order
               where tenant_id='DEMO' and shop_id='SHOP-A' and order_id=any(%s)""",
            (ids,),
        ).fetchone()
        require(row["n"] == len(ids), 422, "TRIAL_ORDERS")


def _count(c, batch):
    # Only the original STARTING / ACCEPTED inbox row owns a session, even
    # after interruption or abort. A DUPLICATE also has a session_id but
    # must never spend a slot. Verify both copies before reporting capacity.
    row = c.execute(
        """with sessions as (
             select session_id from local_session join session_meta using(tenant,session_id)
             where tenant='DEMO' and station=?1 and json_extract(data,'$.trial_id')=?2
           ), scans as (
             select session_id from scan_inbox
             where tenant='DEMO' and station=?1 and state in ('STARTING','ACCEPTED')
             and json_extract(payload,'$._trial.id')=?2
           )
           select (select count(*) from sessions), (select count(*) from scans),
           (select count(*) from (select session_id from scans intersect select session_id from sessions))""",
        (batch["station"], batch["id"]),
    ).fetchone()
    require(row[0] == row[1] == row[2], 409, "TRIAL_UNAVAILABLE")
    return row[0]


def usage(env, batch):
    with _reader(env) as c:
        return _count(c, batch)


def busy(env, station):
    with _reader(env) as c:
        return bool(
            c.execute(
                """select exists(select 1 from local_session where tenant='DEMO' and station=?1
                      and state in ('STARTING','RECORDING','CLOSING')) or
                   exists(select 1 from scan_inbox where tenant='DEMO' and station=?1 and state='WAITING')""",
                (station,),
            ).fetchone()[0]
        )


def _route(env, batch, station, actor, info, ticket):
    require(station in ROLES and station == batch["station"], 403, "TRIAL_SCOPE")
    purpose, role = ROLES[station]
    scan = info["scan_value"]
    require(scan and info["purpose"] == purpose, 403, "TRIAL_SCOPE")
    with _server(env) as c:
        allowed = c.execute(
            """select 1 from station s join role_scope r using(tenant_id,warehouse_id)
               where s.tenant_id='DEMO' and s.station_id=%s and s.enabled and warehouse_id='WH1'
               and s.required_role=%s and s.required_role=r.role_code and r.actor_id=%s
               and r.shop_id='SHOP-A' and r.revoked_at is null and r.expires_at>clock_timestamp()""",
            (station, role, actor),
        ).fetchone()
        require(allowed, 403, "TRIAL_SCOPE")
        if signed_in := batch.get("signed_in"):
            # An old ticket may still be valid for ordinary work but cannot
            # stand in for a ticket issued after this duty assignment.
            valid = c.execute(
                """select 1 from shift_ticket where tenant_id='DEMO' and station_id=%s
                   and actor_id=%s and ticket_id=%s and boot_id=%s and revoked_at is null
                   and not_before>=%s and not_before<=clock_timestamp() and expires_at>clock_timestamp()""",
                (station, actor, ticket, env.boot, datetime.fromisoformat(signed_in)),
            ).fetchone()
            require(valid, 409, "TRIAL_TICKET")
        # Execute the same candidate selection as final evidence registration.
        # An out-of-scope second match must not turn an ambiguous scan into a hit.
        query = dict(purpose=purpose, scan_value=scan, carrier=None)
        matches = orders.lookup(c, None, query, ["SHOP-A"]).data
    candidates = matches["candidates"]
    require(not matches["truncated"] and len(candidates) <= 1, 409, "TRIAL_AMBIGUOUS")
    require(candidates and candidates[0]["order_id"] in batch["orders"], 403, "TRIAL_SCOPE")
    hit = candidates[0]
    return digest([hit[k] for k in ("order_id", "package_id", "return_id", "source_version")])


def install(env, callback):
    """callback resolves the authorized operator and current plan under env.freeze."""

    def admit(c, station, actor, info, op, previous, ticket):
        batch = callback(station, actor)
        if batch is None:
            require(previous is None, 409, "TRIAL_WAITING")
            return None
        if op == "acceptWaiting":
            require(isinstance(previous, dict) and previous.get("id") == batch["id"], 409, "TRIAL_WAITING")
        remaining = batch["limit"] - _count(c, batch)
        require(remaining > 0, 409, "TRIAL_LIMIT")
        route = _route(env, batch, station, actor, info, ticket)
        stamp = dict(id=batch["id"], route=route)
        if op == "acceptWaiting":
            require(previous == stamp, 409, "TRIAL_WAITING")
        else:
            # Do not let later scans strand an already queued parcel after the
            # last place is used. Queuing itself never consumes a place.
            # A new command ID must not bypass physical handover confirmation.
            queued, repeated = c.execute(
                """select count(*), count(*) filter (
                       where json_extract(payload,'$.local_ticket_id')=? or json_extract(payload,'$.scan_value')=?
                   ) from scan_inbox where tenant='DEMO' and station=? and state='WAITING'""",
                (info["local_ticket_id"], info["scan_value"], station),
            ).fetchone()
            require(queued < remaining and not repeated, 409, "TRIAL_WAITING")
        # A slow lookup cannot extend a shift beyond the authorized interval.
        require(
            datetime.fromisoformat(batch["start"]) <= now() < datetime.fromisoformat(batch["end"]),
            409,
            "TRIAL_WINDOW",
        )
        return stamp

    env.supervisor.trial_admission = admit


def metrics(env, batch):
    """Each case contributes once. Count intake by commit time, not client event time.

    The most recent decision is final until a reopen or amendment. A subsequent
    settlement must not count the original approval a second time. Pending includes
    carry-over from earlier shifts and deadlines use the same cutoff as backlog age.
    """
    start, end = (datetime.fromisoformat(batch[k]) for k in ("start", "end"))
    cutoff = min(now(), end)
    with _server(env) as c:
        cases = c.execute(
            """with incoming as (
                select r.return_id,r.deadline_at,e.event_type,e.created_at,e.version
                from return_case r join outbox e on e.tenant_id=r.tenant_id and e.resource_id=r.return_id
                where r.tenant_id='DEMO' and r.shop_id='SHOP-A' and r.order_id=any(%s)
                  and e.created_at<%s and e.scope->>'shop_id'='SHOP-A'
                  and e.event_type in ('RETURN_OPEN','AMEND_REOPEN','AMEND_ADD_EVIDENCE',
                    'AMEND_REPLACE_TRACKING','FACT_RECORD','FACT_CONFIRM','FACT_VOID',
                    'REVIEW_APPROVE','REVIEW_CANCEL','RETURN_FULFILL','RETURN_CANCEL',
                    'RETURN_COMPENSATE','OUTCOME_APPLIED')
              ), stream as (
                select *,max(version) filter (where event_type in ('RETURN_OPEN','AMEND_REOPEN',
                  'AMEND_ADD_EVIDENCE','AMEND_REPLACE_TRACKING','FACT_RECORD','FACT_CONFIRM','FACT_VOID'))
                  over (partition by return_id) as last_open from incoming
              )
              select min(created_at) filter (where event_type='RETURN_OPEN') as arrived,
                min(created_at) filter (where version>last_open) as completed,deadline_at
              from stream group by return_id,deadline_at""",
            (batch["orders"], cutoff),
        ).fetchall()
    summary = dict(arrived=0, completed=0, pending=0, oldest_minutes=0, due_soon=0, overdue=0)
    for case in cases:
        arrival = case["arrived"]
        require(arrival is not None, 409, "TRIAL_UNAVAILABLE")
        summary["arrived"] += int(start <= arrival)
        if case["completed"]:
            summary["completed"] += int(start <= case["completed"])
            continue
        summary["pending"] += 1
        age = int((cutoff - arrival).total_seconds() // 60)
        summary["oldest_minutes"] = max(summary["oldest_minutes"], age)
        if due := case["deadline_at"]:
            summary["overdue"] += int(due <= cutoff)
            summary["due_soon"] += int(cutoff < due <= cutoff + timedelta(hours=1))
    return summary

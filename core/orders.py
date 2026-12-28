"""Atomic full snapshots. Replays, stale changes and review cases have disjoint effects."""

from uuid import uuid4

from psycopg.types.json import Jsonb

from adapters.order_source import prepare
from core.common import digest, require
from core.identity import scopes
from core.uow import Effect


def authorize(c, ctx, b):
    shops = scopes(c, ctx, ["ORDER_SOURCE"])
    require(any(r["shop_id"] == b["shop_id"] for r in shops), 403, "SHOP_DENIED")
    require(
        c.execute(
            """select 1 from source_scope where actor_id=%s and source=%s
                    and platform=%s and shop_id=%s""",
            (ctx.actor, b["source"], b["platform"], b["shop_id"]),
        ).fetchone(),
        403,
        "SOURCE_DENIED",
    )
    return prepare(b)


def apply(c, ctx, b, access):
    pids, lids = access
    t = ctx.tenant
    oid = b["order_id"]
    source = b["source"]
    eid = b["event_id"]
    v = b["source_version"]
    external = (b["platform"], b["shop_id"], b["external_order_no"])
    # Only imports for this pilot tenant serialize; receipt/inspection transactions use ordered row locks.
    c.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))", ("orders:" + t,))
    full = digest(b)
    snap = digest({k: x for k, x in b.items() if k not in ("event_id", "occurred_at")})
    prior = c.execute(
        "select digest from source_event where source=%s and event_id=%s", (source, eid)
    ).fetchone()

    def finish(status, reason=None):
        if not prior:
            c.execute(
                """insert into source_event(tenant_id,source,event_id,digest,result_ref,status,payload)
             values (%s,%s,%s,%s,%s,%s,%s)""",
                (t, source, eid, full, oid, status, Jsonb(b)),
            )
        if status == "REVIEW":
            c.execute(
                "insert into order_review(tenant_id,review_id,source,event_id,reason,snapshot) values (%s,%s,%s,%s,%s,%s)",
                (t, uuid4(), source, eid, reason, Jsonb(b)),
            )
        return Effect(
            {"event_id": eid, "status": status, "source_version": v},
            "ORDER_" + status,
            oid,
            v,
            "ORDER_" + status if status in ("APPLIED", "REVIEW") else None,
            {"source_version": v, "status": status, "reason": reason},
            {"shop_id": b["shop_id"]},
        )

    if prior:
        if prior["digest"] == full:
            return finish("DUPLICATE")
        return finish("REVIEW", "EVENT_CONTENT_CHANGED")
    rows = c.execute(
        """select * from sale_order where order_id=%s or
             (platform=%s and shop_id=%s and external_order_no=%s) order by order_id for update""",
        (oid, *external),
    ).fetchall()
    current = rows[0] if rows else None
    if current:
        if len(rows) != 1 or (
            current["order_id"],
            current["platform"],
            current["shop_id"],
            current["external_order_no"],
        ) != (oid, *external):
            return finish("REVIEW", "MAPPING_CONFLICT")
        prior_version = current["source_version"]
        if v < prior_version:
            return finish("STALE")
        if v == prior_version:
            hist = c.execute(
                "select digest from order_history where order_id=%s and version=%s", (oid, v)
            ).fetchone()
            if hist and hist["digest"] == snap:
                return finish("DUPLICATE")
            return finish("REVIEW", "SAME_VERSION_CHANGED")
    else:
        prior_version = 0
    if v != prior_version + 1:
        return finish("REVIEW", "VERSION_GAP")
    packages = {p["package_id"]: p for p in b["packages"]}
    lines = {line["package_line_id"]: (p["package_id"], line) for p in b["packages"] for line in p["lines"]}
    parcels = c.execute(
        "select * from parcel where package_id=any(%s) or order_id=%s order by package_id for update",
        (sorted(pids), oid),
    ).fetchall()
    if any(r["order_id"] != oid for r in parcels):
        return finish("REVIEW", "PACKAGE_COLLISION")
    persisted = c.execute(
        """select * from parcel_line where package_line_id=any(%s) or order_id=%s
                         order by package_line_id for update""",
        (sorted(lids), oid),
    ).fetchall()
    for old in persisted:
        if old["order_id"] != oid:
            return finish("REVIEW", "LINE_COLLISION")
        pair = lines.get(old["package_line_id"])
        used = old["reserved"] + old["consumed"]
        if not pair:
            if used:
                return finish("REVIEW", "REFERENCED_REMOVAL")
            continue
        pid, new = pair
        if new["quantity"] < used:
            return finish("REVIEW", "BELOW_COMMITTED")
        if (old["package_id"], old["unit"], old["sku_id"], old["batch_id"], old["category"]) != (
            pid,
            new["unit"],
            new["sku_id"],
            new["batch_id"],
            new["sku_category"],
        ):
            return finish("REVIEW", "LINE_REDEFINED")
    at = c.execute("select clock_timestamp() t").fetchone()["t"]
    if current:
        c.execute(
            "update order_history set valid_until=%s where order_id=%s and valid_until is null", (at, oid)
        )
        c.execute(
            "update sale_order set source_version=%s,event_at=%s where order_id=%s",
            (v, b["occurred_at"], oid),
        )
        c.execute("update parcel_line set active=false where order_id=%s", (oid,))
        c.execute("update parcel set active=false where order_id=%s", (oid,))
    else:
        c.execute(
            "insert into sale_order values(%s,%s,%s,%s,%s,%s,%s)", (t, oid, *external, v, b["occurred_at"])
        )
    for pid, p in packages.items():
        c.execute(
            """insert into parcel(tenant_id,package_id,order_id,carrier,tracking_no,source_version)
          values (%s,%s,%s,%s,%s,%s) on conflict(tenant_id,package_id) do update set
          carrier=excluded.carrier, tracking_no=excluded.tracking_no,source_version=excluded.source_version, active=true""",
            (t, pid, oid, p["carrier"], p["tracking_no"], v),
        )
    for lid, (pid, line) in lines.items():
        c.execute(
            """insert into parcel_line(tenant_id,package_line_id,order_id,package_id,sku_id,category,batch_id,unit,qty)
          values(%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict(tenant_id,package_line_id)
          do update set qty=excluded.qty,active=true""",
            (
                t,
                lid,
                oid,
                pid,
                line["sku_id"],
                line["sku_category"],
                line["batch_id"],
                line["unit"],
                line["quantity"],
            ),
        )
    c.execute(
        """insert into order_history(tenant_id,order_id,version,digest,snapshot,valid_from) values(%s,%s,%s,%s,%s,%s)""",
        (t, oid, v, snap, Jsonb(b), at),
    )
    return finish("APPLIED")


def lookup_scope(c, ctx, b):
    shops = {r["shop_id"] for r in scopes(c, ctx, ["PACKER", "RECEIVER", "SUPERVISOR"])}
    if b["shop_id"] is not None:
        require(b["shop_id"] in shops, 403, "SHOP_DENIED")
        return [b["shop_id"]]
    return sorted(shops)


def lookup(c, ctx, b, shops):
    scan = b["scan_value"]
    carrier = b["carrier"]
    if b["purpose"] == "SHIPMENT":
        rows = c.execute(
            """select o.order_id,p.package_id,null::text return_id,o.source_version
          from sale_order o join parcel p using(tenant_id,order_id)
          where o.shop_id=any(%s) and p.active and p.tracking_no=%s and (%s::text is null or p.carrier=%s)
          order by o.order_id,p.package_id limit 51""",
            (shops, scan, carrier, carrier),
        ).fetchall()
    else:
        # V1.1 provides a list of return numbers, no authoritative reverse carrier field.
        rows = c.execute(
            """select distinct o.order_id,p.package_id,r.return_id,o.source_version
            from return_case r join sale_order o using(tenant_id,order_id)
            join return_line l using(tenant_id,return_id,order_id)
            join parcel_line p using(tenant_id,order_id,package_line_id)
            where o.shop_id=any(%s) and r.expected_tracking ? %s and r.kind='RETURN_REFUND'
            and r.status not in ('CLOSED','CANCELLED') and l.reserved>0
            order by o.order_id,p.package_id,r.return_id limit 51""",
            (shops, scan),
        ).fetchall()
    return Effect(
        {"truncated": len(rows) > 50, "candidates": [dict(r, scan_tail=scan[-4:]) for r in rows[:50]]},
        "READ_RESULT",
        "parcel_lookup",
        1,
        detail={"count": min(50, len(rows)), "purpose": b["purpose"]},
    )


def repeat_lookup(c, ctx, b, access, prior):
    # Filter again on replay. Never return an old candidate after reassignment.
    current = lookup(c, ctx, b, access).data
    require(current == prior, 409, "CANDIDATES_CHANGED")
    return prior

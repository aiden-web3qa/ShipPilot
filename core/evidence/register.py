"""One immutable manifest; changing an order association is a different operation."""

import json
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from core import orders, weight
from core.common import Problem, digest, now, require, utc
from core.identity import scopes, station_auth
from core.uow import Effect
from edge.manifest import canonical


def uuid_text(v):
    try:
        require(str(UUID(v)) == v, 422, "BAD_UUID")
        return v
    except (ValueError, TypeError) as exc:
        raise Problem(422, "BAD_UUID") from exc


def coverage(m):
    roles = {a["role"] for a in m["assets"]}
    orig = {a["view"] for a in m["assets"] if a["role"] == "VIDEO" and a["source_asset_id"] is None}
    miss = [k for k in ("TRACE", "FRAME", "SEAL") if k not in roles]
    miss.extend("VIDEO_" + v.upper() for v in ("top", "side") if v not in orig)
    if m["purpose"] == "RETURN" and "RETURN_OPEN" not in roles:
        miss.append("RETURN_OPEN")
    if weight.check(m["weight"])["disposition"] != "OK":
        miss.append("WEIGHT_REVIEW")
    if m["gaps"]:
        miss.append("GAPS")
    return miss


def allowed(c, ctx, b):
    m = b["manifest"]
    raw = canonical(m)
    require(digest(m) == b["manifest_sha256"], 422, "MANIFEST_MISMATCH")
    station, _ = station_auth(c, ctx, {"station_id": m["station_id"]})
    require(
        ctx.actor == m["operator_id"]
        and station["required_role"] == ("PACKER" if m["purpose"] == "SHIPMENT" else "RECEIVER"),
        403,
        "STATION_PURPOSE",
    )
    uuid_text(m["evidence_id"])
    for k in ("boot_id", "shift_ticket_id", "session_id"):
        uuid_text(m[k])
    ticket = c.execute("select * from shift_ticket where ticket_id=%s", (m["shift_ticket_id"],)).fetchone()
    require(
        ticket
        and ticket["station_id"] == m["station_id"]
        and ticket["actor_id"] == ctx.actor
        and str(ticket["boot_id"]) == m["boot_id"],
        403,
        "TICKET_MISMATCH",
    )
    first = datetime.fromisoformat(m["recorded_at"])
    last = max(datetime.fromisoformat(a["captured_at"]) for a in m["assets"])
    measured = m["weight"]["weighed_at"]
    if measured:
        require(
            first <= datetime.fromisoformat(measured) <= last + timedelta(seconds=1), 422, "WEIGHING_TIME"
        )
    require(first <= last <= now() + timedelta(seconds=5), 422, "CAPTURE_TIME")
    ok = (
        ticket["not_before"] <= first < ticket["expires_at"]
        and last <= ticket["expires_at"]
        and (not ticket["revoked_at"] or last < ticket["revoked_at"])
        and m["config_sha256"] == ticket["body"]["config_sha256"] == station["config_sha256"]
        and "CAPTURE" in ticket["body"]["allowed_actions"]
        and "SEAL" in ticket["body"]["allowed_actions"]
    )
    return raw, ok


def record(c, eid, lock=False):
    row = c.execute(
        """select e.*,b.order_id,b.return_id,b.package_id from evidence e left join binding b using(tenant_id,evidence_id,mapping_version)
          where e.evidence_id=%s"""
        + (" for update of e" if lock else ""),
        (uuid_text(eid),),
    ).fetchone()
    require(row, 404, "NOT_VISIBLE")
    return row


def can_see(c, ctx, r, write=False):
    # A reassignment cannot grant a new shop access to the former shop's source material.
    if r["mapping_version"] > 1:
        visible = [
            s["shop_id"]
            for s in scopes(
                c, ctx, ["PACKER", "RECEIVER"] if ctx.cert else ["REVIEWER", "SUPERVISOR", "APPEAL"]
            )
        ]
        require(
            not c.execute(
                "select 1 from binding b join sale_order o using(tenant_id,order_id) where b.evidence_id=%s and not(o.shop_id=any(%s))",
                (r["evidence_id"], visible),
            ).fetchone(),
            404,
            "NOT_VISIBLE",
        )
    if ctx.cert:
        station_auth(c, ctx, {"station_id": r["station_id"]})
        require(r["manifest"]["operator_id"] == ctx.actor, 404, "NOT_VISIBLE")
        if r["order_id"]:
            shops = [x["shop_id"] for x in scopes(c, ctx, ["PACKER", "RECEIVER"])]
            require(
                c.execute(
                    "select 1 from sale_order where shop_id=any(%s) and order_id=%s", (shops, r["order_id"])
                ).fetchone(),
                404,
                "NOT_VISIBLE",
            )
    else:
        require(not write, 403, "DEVICE_REQUIRED")
        rights = scopes(c, ctx, ["REVIEWER", "SUPERVISOR", "APPEAL"])
        require(
            r["order_id"]
            and c.execute(
                "select 1 from sale_order where shop_id=any(%s) and order_id=%s",
                ([x["shop_id"] for x in rights], r["order_id"]),
            ).fetchone(),
            404,
            "NOT_VISIBLE",
        )


def status(c, r):
    eid = str(r["evidence_id"])
    m = r["manifest"]
    signed = r["integrity"] == "VERIFIED"
    receipt = None
    if signed:
        rec = c.execute(
            "select * from receipt where evidence_id=%s and signed_at is not null", (eid,)
        ).fetchone()
        require(rec, 503, "RECEIPT_MISSING")
        receipt = dict(body=json.loads(bytes(rec["canonical_body"])), signature_b64=rec["signature_b64"])
    shipment = None
    if m["purpose"] == "SHIPMENT":
        w = m["weight"]
        shipment = dict(
            evidence_id=eid,
            order_id=r["order_id"],
            package_id=r["package_id"],
            tracking_no=m["scan_value"],
            sku_category=None,
            gross_weight_g=w["gross_weight_g"],
            net_weight_g=w["net_weight_g"],
            has_ice_pack=w["has_ice_pack"],
            weighing_trace_json=w["weighing_trace_json"],
            video_object_key=None,
            keyframe_keys=[],
            embedding_vector=None,
            video_sha256=None,
            tsa_token_key=None,
            station_id=m["station_id"],
            operator_id=m["operator_id"],
            recorded_at=m["recorded_at"],
        )
        if receipt:
            for a, obj in zip(m["assets"], receipt["body"]["objects"], strict=True):
                if a["role"] == "VIDEO" and a["view"] == "top" and not shipment["video_object_key"]:
                    shipment.update(video_object_key=obj["object_ref"], video_sha256=a["sha256"])
                if a["role"] in ("FRAME", "SEAL"):
                    shipment["keyframe_keys"].append(obj["object_ref"])
    return dict(
        evidence_id=eid,
        version=r["version"],
        binding=r["binding_status"],
        integrity=r["integrity"],
        completeness=r["completeness"],
        time_proof="SERVER_SIGNED" if signed else "PENDING",
        manifest_sha256=r["manifest_sha256"],
        receipt=receipt,
        shipment=shipment,
        missing_items=r["missing_items"],
        mapping_version=r["mapping_version"],
        return_id=r["return_id"],
        package_id=r["package_id"],
    )


def apply(c, ctx, b, auth):
    raw, ok = auth
    m = b["manifest"]
    eid = m["evidence_id"]
    scope = dict(station=m["station_id"])
    c.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))", (eid,))
    if c.execute("select 1 from evidence where evidence_id=%s", (eid,)).fetchone():
        old = record(c, eid)
        can_see(c, ctx, old, True)
        require(bytes(old["canonical_manifest"]) == raw, 409, "MANIFEST_CONFLICT")
        original = c.execute(
            "select * from binding where evidence_id=%s order by mapping_version limit 1", (eid,)
        ).fetchone()
        require(
            (
                original["order_id"],
                original["package_id"],
                original["return_id"],
                original["mapping_version"] or None,
                str(old["parent_id"]) if old["parent_id"] else None,
            )
            == tuple(
                b[k]
                for k in ("order_id", "package_id", "return_id", "mapping_version", "parent_evidence_id")
            ),
            409,
            "BINDING_CONFLICT",
        )
        return Effect(status(c, old), "EVIDENCE_REPLAY", eid, old["version"])
    miss = coverage(m)
    bound = b["order_id"] is not None
    if bound:
        require(b["mapping_version"] == 1 and m["scan_value"], 422, "BAD_MAPPING")
        q = dict(purpose=m["purpose"], scan_value=m["scan_value"], shop_id=None, carrier=None)
        rows = orders.lookup(c, ctx, q, orders.lookup_scope(c, ctx, q)).data["candidates"]
        require(
            any(all(hit[k] == b[k] for k in ("order_id", "package_id", "return_id")) for hit in rows),
            409,
            "BAD_BINDING",
        )
        if b["return_id"]:
            require(
                c.execute(
                    "select 1 from return_case where return_id=%s and status not in ('CANCELLED','CLOSED') for share",
                    (b["return_id"],),
                ).fetchone(),
                409,
                "CLOSED_CASE",
            )
        require(
            c.execute(
                "select 1 from parcel where order_id=%s and package_id=%s and active for share",
                (b["order_id"], b["package_id"]),
            ).fetchone(),
            409,
            "INACTIVE_PARCEL",
        )
    if b["parent_evidence_id"]:
        parent = record(c, b["parent_evidence_id"])
        can_see(c, ctx, parent, True)
        require(
            parent["manifest"]["purpose"] == m["purpose"]
            and all(parent[k] == b[k] for k in ("order_id", "return_id", "package_id")),
            409,
            "PARENT_MISMATCH",
        )
    mv = int(bound)
    ids = (ctx.tenant, eid)
    require(
        c.execute(
            """insert into evidence(tenant_id,evidence_id,station_id,local_ticket_id,parent_id,manifest_sha256,canonical_manifest,manifest,mapping_version,binding_status,integrity,completeness,missing_items,issue)
         values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict do nothing""",
            (
                *ids,
                m["station_id"],
                m["local_ticket_id"],
                b["parent_evidence_id"],
                b["manifest_sha256"],
                raw,
                Jsonb(m),
                mv,
                "BOUND" if bound else "UNBOUND",
                "REGISTERED" if ok else "QUARANTINED",
                "PARTIAL" if miss else "COMPLETE",
                Jsonb(miss),
                None if ok else Jsonb(dict(code="TICKET_WINDOW")),
            ),
        ).rowcount,
        409,
        "SESSION_CONFLICT",
    )
    c.execute(
        "insert into binding values(%s,%s,%s,%s,%s,%s,clock_timestamp(),null,'INITIAL')",
        (*ids, mv, b["order_id"], b["package_id"], b["return_id"]),
    )
    for a in m["assets"]:
        require(
            c.execute(
                """insert into asset(tenant_id,evidence_id,asset_id,seq,role,n_bytes,sha256)
         values(%s,%s,%s,%s,%s,%s,%s) on conflict do nothing""",
                (*ids, a["asset_id"], a["seq"], a["role"], a["bytes"], a["sha256"]),
            ).rowcount,
            409,
            "ASSET_CONFLICT",
        )
    action = "REGISTERED" if ok else "QUARANTINED"
    return Effect(status(c, record(c, eid)), action, eid, 1, "EVIDENCE_" + action, scope=scope)


def read(c, ctx, params, eid=None):
    if eid:
        r = record(c, eid)
        can_see(c, ctx, r)
        return status(c, r)
    status_filter = params.get("status")
    require(
        status_filter is None
        or status_filter
        in (
            "REGISTERED",
            "UPLOADING",
            "VERIFYING",
            "SIGN_PENDING",
            "VERIFIED",
            "QUARANTINED",
            "UNBOUND",
            "BOUND",
            "CONFLICT",
        ),
        422,
        "BAD_STATUS",
    )
    if ctx.cert:
        station, _ = station_auth(c, ctx, {})
        names = [station["station_id"]]
        roles = ["PACKER", "RECEIVER"]
    else:
        names = []
        roles = ["REVIEWER", "SUPERVISOR", "APPEAL"]
    shops = sorted({r["shop_id"] for r in scopes(c, ctx, roles)})
    warehouses = sorted(
        {s["warehouse_id"] for s in scopes(c, ctx, roles) if s["role_code"] == "SUPERVISOR"}
    )
    token = digest(["evidence", ctx.tenant, ctx.actor, status_filter, names, shops, warehouses])
    c.execute("delete from return_page where as_of<clock_timestamp()-interval '15 minutes'")
    try:
        limit = int(params.get("limit", "30"))
        require(1 <= limit <= 100, 422, "LIMIT")
        start = 0
        if params.get("cursor"):
            cursor, pos = params["cursor"].split(".")
            start = int(pos)
            page = c.execute(
                "select * from return_page where cursor_id=%s and scope_hash=%s", (uuid_text(cursor), token)
            ).fetchone()
            require(page and start > 0 and start < len(page["payload"]), 409, "EXPIRED_CURSOR")
            items = page["payload"]
            stamp = page["as_of"]
            water = page["watermark"]
        else:
            cursor = str(uuid4())
            stamp = now()
            rows = c.execute(
                """select e.*,(select coalesce(max(stream_seq),0) from outbox) as water from evidence e join binding b using(tenant_id,evidence_id,mapping_version) left join sale_order o using(tenant_id,order_id)
              where (%s::text is null or e.integrity=%s or e.binding_status=%s) and
              ((%s and e.station_id=any(%s) and e.manifest->>'operator_id'=%s and (b.order_id is null or o.shop_id=any(%s))) or
               (%s and (o.shop_id=any(%s) or (b.order_id is null and e.station_id in(select station_id from station where warehouse_id=any(%s)))))) order by e.manifest->>'recorded_at' desc,e.evidence_id""",
                (
                    status_filter,
                    status_filter,
                    status_filter,
                    bool(names),
                    names,
                    ctx.actor,
                    shops,
                    not names,
                    shops,
                    warehouses,
                ),
            ).fetchall()
            items = []
            water = str(rows[0]["water"]) if rows else "0"
            for r in rows:
                m = r["manifest"]
                items.append(
                    dict(
                        evidence_id=str(r["evidence_id"]),
                        version=r["version"],
                        local_ticket_id=m["local_ticket_id"],
                        station_id=m["station_id"],
                        scan_tail=m["scan_value"][-4:] if m["scan_value"] else None,
                        recorded_at=m["recorded_at"],
                        binding=r["binding_status"],
                        integrity=r["integrity"],
                        missing_items=r["missing_items"],
                    )
                )
            if len(items) > limit:
                c.execute(
                    "insert into return_page values(%s,%s,%s,%s,%s,%s)",
                    (ctx.tenant, cursor, token, water, stamp, Jsonb(items)),
                )
    except ValueError as e:
        raise Problem(422, "CURSOR") from e
    return dict(
        items=items[start : start + limit],
        as_of=utc(stamp),
        resume_cursor=water,
        next_cursor=cursor + "." + str(start + limit) if start + limit < len(items) else None,
    )

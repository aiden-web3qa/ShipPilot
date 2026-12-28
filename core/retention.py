"""A permit only identifies removable station copies. Never delete from the object store."""

import json
from datetime import datetime, timedelta
from uuid import uuid4

from psycopg.types.json import Jsonb

from core.binding import authorized, revoke_permits
from core.common import Problem, now, require, utc
from core.evidence.register import can_see, record
from core.uow import Effect
from edge.seal import fingerprint
from edge.verify import verify


def hold(c, x, b, rights):
    eid = b["_target"]
    e = record(c, eid, True)
    require(authorized(c, x, e, b, rights), 404, "NOT_VISIBLE")
    require(
        e["version"] == b["expected_version"] and e["integrity"] != "SIGN_PENDING", 409, "EVIDENCE_CHANGED"
    )
    if b["action"] == "HOLD":
        require(
            b["hold_id"] is None and b["review_at"] and datetime.fromisoformat(b["review_at"]) > now(),
            422,
            "HOLD_PERIOD",
        )
        hid = str(uuid4())
        c.execute(
            "insert into hold values(%s,%s,%s,%s,%s,clock_timestamp(),%s,null,null)",
            (x.tenant, hid, eid, b["reason"], x.actor, b["review_at"]),
        )
    else:
        hid = b["hold_id"]
        require(hid and b["review_at"] is None, 422, "RELEASE_TARGET")
        require(
            c.execute(
                "update hold set released_at=clock_timestamp(),release_actor=%s where hold_id=%s and evidence_id=%s and released_at is null",
                (x.actor, hid, eid),
            ).rowcount,
            409,
            "HOLD_CHANGED",
        )
    revoke_permits(c, eid)
    c.execute("update evidence set version=version+1 where evidence_id=%s", (eid,))
    frozen = bool(
        c.execute("select 1 from hold where evidence_id=%s and released_at is null", (eid,)).fetchone()
    )
    return Effect(
        dict(hold_id=hid, evidence_version=e["version"] + 1, frozen=frozen),
        b["action"],
        eid,
        e["version"] + 1,
        "RETENTION_CHANGED",
        dict(reason=b["reason"], hold=hid),
    )


def owner(c, x, op, target):
    if op == "confirmRelease":
        p = c.execute("select evidence_id from release_permit where permit_id=%s", (target,)).fetchone()
        require(p, 404, "PERMIT_NOT_FOUND")
        target = str(p["evidence_id"])
    can_see(c, x, record(c, target), True)


def check(c, x, e, b, ids, receipt, deps):
    eid = e["evidence_id"]
    can_see(c, x, e, True)
    from core.grants import gate

    shop = c.execute("select shop_id from sale_order where order_id=%s", (e["order_id"],)).fetchone()
    require(shop, 409, "NOT_BOUND")
    gate(c, shop["shop_id"], "recycle")
    require(
        e["version"] == b["expected_evidence_version"]
        and e["mapping_version"] == b["expected_mapping_version"]
        and e["manifest_sha256"] == b["manifest_sha256"]
        and e["integrity"] == "VERIFIED"
        and e["binding_status"] == "BOUND",
        409,
        "STALE_RELEASE",
    )
    require(e["retain_until"] and e["retain_until"] <= now(), 409, "RETENTION_REQUIRED")
    require(
        not c.execute(
            """select 1 from hold where evidence_id=%s and released_at is null union all
      select 1 from binding_task where evidence_id=%s and status='PENDING' union all
      select 1 from return_case where order_id=%s and status not in ('CLOSED','CANCELLED') union all
      select 1 from assignment a join return_case r using(tenant_id,return_id) where r.order_id=%s and a.state='OPEN' union all
      select 1 from read_lease l join access_grant g using(tenant_id,grant_id)
      where l.closed_at is null and l.expires_at>clock_timestamp() and
       (g.asset_id in (select asset_id from asset where evidence_id=%s) or g.export_id in
       (select export_id from export_job j join return_case using(tenant_id,return_id) where order_id=%s or j.snapshot::text like %s))""",
            (eid, eid, e["order_id"], e["order_id"], eid, e["order_id"], "%" + str(eid) + "%"),
        ).fetchone(),
        409,
        "DISPUTE_OR_READER",
    )
    row = c.execute(
        "select * from receipt where receipt_id=%s and evidence_id=%s and signed_at is not null",
        (receipt, eid),
    ).fetchone()
    require(row and row["manifest_sha256"] == b["manifest_sha256"], 409, "RECEIPT_CHANGED")
    objects = [
        dict(
            asset_id=str(a["asset_id"]),
            bytes=a["n_bytes"],
            sha256=a["sha256"],
            object_ref=a["object_ref"],
            version_id=a["version_id"],
        )
        for a in c.execute("select * from asset where evidence_id=%s order by seq", (eid,))
    ]
    require(
        ids and len(set(ids)) == len(ids) and set(ids) <= {o["asset_id"] for o in objects},
        409,
        "INVALID_ASSET_SET",
    )
    keys = getattr(deps.local, "receipt_keys", {})
    require(keys and deps.storage, 503, "NO_RECOVERY_PROOF")
    packet = dict(body=json.loads(bytes(row["canonical_body"])), signature_b64=row["signature_b64"])
    verify(packet, e["manifest"], x.tenant, objects, keys)
    try:
        for o in objects:
            path = deps.storage.path(o["object_ref"], o["version_id"])
            require(fingerprint(path) == (o["bytes"], o["sha256"]), 409, "REMOTE_CHANGED")
    except OSError as exc:
        raise Problem(409, "REMOTE_UNAVAILABLE") from exc


def view(p):
    return dict(
        permit_id=str(p["permit_id"]),
        evidence_id=str(p["evidence_id"]),
        cleanup_batch=str(p["cleanup_batch"]),
        owner_station_id=p["station_id"],
        version=p["version"],
        evidence_version=p["evidence_version"],
        mapping_version=p["mapping_version"],
        asset_ids=p["asset_ids"],
        expires_at=utc(p["expires_at"]),
        state=p["state"],
    )


def permit(c, x, b, st, deps):
    eid = b["_target"]
    e = record(c, eid, True)
    check(c, x, e, b, b["asset_ids"], b["receipt_id"], deps)
    previous = c.execute(
        "select * from release_permit where evidence_id=%s and cleanup_batch=%s for update",
        (eid, b["cleanup_batch"]),
    ).fetchone()
    if previous:
        require(
            previous["expires_at"] > now()
            and previous["state"] in ("ISSUED", "CONFIRMED")
            and previous["asset_ids"] == b["asset_ids"]
            and previous["evidence_version"] == e["version"],
            409,
            "PERMIT_CHANGED",
        )
        return Effect(view(previous), "PERMIT_REPLAY", eid, e["version"])
    c.execute(
        "update release_permit set state='EXPIRED' where evidence_id=%s and state in ('ISSUED','CONFIRMED') and expires_at<=clock_timestamp()",
        (eid,),
    )
    p = c.execute(
        """insert into release_permit values(%s,%s,%s,%s,%s,%s,1,%s,%s,%s,%s,'ISSUED') on conflict do nothing returning *""",
        (
            x.tenant,
            uuid4(),
            eid,
            b["receipt_id"],
            b["cleanup_batch"],
            st["station_id"],
            e["version"],
            e["mapping_version"],
            Jsonb(b["asset_ids"]),
            now() + timedelta(seconds=90),
        ),
    ).fetchone()
    require(p, 409, "PERMIT_BUSY")
    return Effect(view(p), "RELEASE_REQUEST", eid, e["version"], "PERMIT_ISSUED")


def confirm(c, x, b, st, deps):
    tid = b["_target"]
    found = c.execute("select evidence_id from release_permit where permit_id=%s", (tid,)).fetchone()
    e = record(c, str(found["evidence_id"]), True)
    p = c.execute("select * from release_permit where permit_id=%s for update", (tid,)).fetchone()
    require(
        p["station_id"] == st["station_id"]
        and str(p["cleanup_batch"]) == b["cleanup_batch"]
        and p["state"] in ("ISSUED", "CONFIRMED")
        and b["permit_version"] in ({1} if p["state"] == "ISSUED" else {1, 2})
        and p["evidence_version"] == e["version"]
        and p["mapping_version"] == e["mapping_version"],
        409,
        "PERMIT_CHANGED",
    )
    check(c, x, e, b, p["asset_ids"], p["receipt_id"], deps)
    p = c.execute(
        """update release_permit set version=2,state='CONFIRMED' where permit_id=%s and expires_at>clock_timestamp() returning *""",
        (tid,),
    ).fetchone()
    require(p, 409, "EXPIRED")
    return Effect(view(p), "RELEASE_CONFIRM", str(e["evidence_id"]), e["version"], "PERMIT_CONFIRMED")

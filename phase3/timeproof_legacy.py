"""Read the signed version exactly once. Never add clock fields to signed bytes."""

import json
from base64 import b64decode, b64encode
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from core.common import Problem, now, require, utc, validate
from core.evidence.register import uuid_text
from edge.manifest import canonical

DEMO_ID = "legacy-10"


@dataclass(frozen=True)
class Trust:
    public: Ed25519PublicKey
    start: datetime
    stop: datetime | None = None
    revoked: datetime | None = None
    uncertain: bool = False

    def resolve(self, when):
        require(
            not self.uncertain
            and self.start <= when
            and all(t is None or when < t for t in (self.stop, self.revoked)),
            409,
            "KEY_INTERVAL_UNKNOWN",
        )
        return self.public


def _format10(m):
    # Narrow synthetic 1.0 reader. Reject mixed, undeclared or ambiguous wire formats.
    keys = {
        "schema_version",
        "manifest_version",
        "evidence_id",
        "station_id",
        "recorded_at",
        "clock_status",
        "purpose",
        "assets",
    }
    require(
        set(m) == keys and type(m["manifest_version"]) is int and m["manifest_version"] == 1,
        422,
        "LEGACY_FORMAT",
    )
    require(
        isinstance(m["assets"], list) and m["assets"] and m["purpose"] in ("SHIPMENT", "RETURN"),
        422,
        "LEGACY_FORMAT",
    )
    known = set()
    for a in m["assets"]:
        require(
            set(a) == {"asset_id", "role", "sha256", "bytes", "captured_at"} and a["asset_id"] not in known,
            422,
            "LEGACY_ASSET",
        )
        uuid_text(a["asset_id"])
        known.add(a["asset_id"])
    return rfc8785.dumps(m)


def project(raw: bytes, packet: dict, objects: list, ring: dict[str, Trust], tenant="DEMO"):
    m = json.loads(raw)
    require(isinstance(m, dict) and m.get("schema_version") in ("1.0", "1.1"), 422, "UNSUPPORTED_MANIFEST")
    wire = _format10(m) if m["schema_version"] == "1.0" else canonical(m)
    require(wire == raw, 409, "NON_CANONICAL")
    validate("Receipt", packet)
    body = packet["body"]
    require(body["key_id"] in ring, 409, "UNTRUSTED_KEY")
    stamp = datetime.fromisoformat(body["received_at"])
    key = ring[body["key_id"]].resolve(stamp)
    try:
        key.verify(b64decode(packet["signature_b64"], validate=True), rfc8785.dumps(body))
    except (InvalidSignature, ValueError) as exc:
        raise Problem(409, "INVALID_SIGNATURE") from exc
    digest = sha256(raw).hexdigest()
    require(
        body["tenant_id"] == tenant
        and body["manifest_version"] == m["manifest_version"]
        and body["evidence_id"] == m["evidence_id"]
        and digest == body["manifest_sha256"],
        409,
        "RECEIPT_TARGET",
    )
    require(
        body["objects"] == objects
        and len(objects) == len(m["assets"])
        and all(
            all(a[k] == o[k] for k in ("asset_id", "sha256", "bytes"))
            for a, o in zip(m["assets"], objects, strict=True)
        ),
        409,
        "RECEIPT_ASSET",
    )
    return dict(
        schema_version=m["schema_version"],
        manifest_version=m["manifest_version"],
        manifest_sha256=digest,
        evidence_id=m["evidence_id"],
        captured_at=m["recorded_at"],
        clock_status=m["clock_status"],
        received_at=body["received_at"],
        receipt_id=body["receipt_id"],
        key_id=body["key_id"],
        receipt_type="SERVER_SIGNED",
        receipt_verified=True,
        projection_version="1.1",
        monotonic_known=any(a.get("clock") is not None for a in m["assets"])
        if m["schema_version"] == "1.1"
        else None,
        gap_count=len(m["gaps"]) if "gaps" in m else None,
        station_id=m["station_id"],
        purpose=m["purpose"],
    )


def old_station():
    # Generate one immutable test packet, retire its signer, keep public keys only.
    at = now()
    receipt_at = at - timedelta(days=1)
    captured = receipt_at - timedelta(days=1, minutes=10)
    old = Ed25519PrivateKey.generate()
    obj = dict(
        asset_id=str(uuid4()),
        sha256=sha256(b"synthetic-v1-frame").hexdigest(),
        bytes=len(b"synthetic-v1-frame"),
    )
    target = {**obj, "object_ref": "DEMO-FRAME", "version_id": "legacy-01"}
    m = dict(
        schema_version="1.0",
        manifest_version=1,
        evidence_id=str(uuid4()),
        purpose="SHIPMENT",
        station_id="ST-03",
        recorded_at=utc(captured),
        clock_status="UNKNOWN",
        assets=[dict(**obj, role="FRAME", captured_at=utc(captured))],
    )
    raw = _format10(m)
    body = dict(
        evidence_id=m["evidence_id"],
        receipt_id=str(uuid4()),
        tenant_id="DEMO",
        algorithm="Ed25519",
        manifest_sha256=sha256(raw).hexdigest(),
        manifest_version=1,
        objects=[target],
        key_id="retired-1",
        received_at=utc(receipt_at),
    )
    packet = dict(body=body, signature_b64=b64encode(old.sign(rfc8785.dumps(body))).decode())
    rotate_at = at - timedelta(hours=2)
    ring = {
        "retired-1": Trust(old.public_key(), at - timedelta(days=14), rotate_at),
        "current-2": Trust(Ed25519PrivateKey.generate().public_key(), rotate_at),
    }
    return raw, packet, [target], ring


RECENT_LIMIT = 100
VISIBLE = """select distinct e.evidence_id::text as eid,r.signed_at
       from receipt r join evidence e using (tenant_id,evidence_id)
       join binding b using (tenant_id,evidence_id,mapping_version)
       join sale_order o using (tenant_id,order_id)
       where o.shop_id='SHOP-A' and r.signed_at is not null and e.integrity='VERIFIED'
       and not exists(select 1 from binding b2 join sale_order o2 using(tenant_id,order_id)
          where b2.tenant_id=e.tenant_id and b2.evidence_id=e.evidence_id and o2.shop_id<>'SHOP-A')"""


def available(c, eid=None):
    if eid is not None:
        rows = c.execute(VISIBLE + " and e.evidence_id::text=%s", (eid,))
    else:
        rows = c.execute(VISIBLE + " order by r.signed_at desc,eid limit %s", (RECENT_LIMIT,))
    return [DEMO_ID] + [row["eid"] for row in rows.fetchall()]


def outstanding(c):
    # Preserve older work even when new receipts displace it from the recent list.
    rows = c.execute(
        """select source_id,state from p3_timeproof
           where shop_id='SHOP-A' and state in ('TSA_PENDING','QUEUED','FAILED')
           and (source_id=%s or source_id in (select eid from ("""
        + VISIBLE
        + """) visible))
           order by created_at,source_id""",
        (DEMO_ID,),
    )
    return {row["source_id"]: row["state"] for row in rows.fetchall()}


def source(c, env, eid):
    if eid == DEMO_ID:
        return project(*env.timeproof.legacy)
    require(eid in available(c, eid), 404, "NOT_VISIBLE")
    r = c.execute(
        """select e.canonical_manifest,e.manifest,e.manifest_sha256,r.canonical_body,r.signature_b64,
       r.key_id,r.receipt_id,r.manifest_sha256 as ref from receipt r join evidence e using (tenant_id,evidence_id)
       where r.evidence_id=%s and r.signed_at is not null""",
        (eid,),
    ).fetchone()
    require(
        r
        and r["manifest_sha256"] == r["ref"]
        and canonical(r["manifest"]) == bytes(r["canonical_manifest"]),
        409,
        "MANIFEST_CHANGED",
    )
    raw = bytes(r["canonical_body"])
    packet = dict(body=json.loads(raw), signature_b64=r["signature_b64"])
    require(
        rfc8785.dumps(packet["body"]) == raw
        and packet["body"]["receipt_id"] == str(r["receipt_id"])
        and packet["body"]["key_id"] == r["key_id"],
        409,
        "RECEIPT_TARGET",
    )
    items = c.execute(
        """select asset_id::text as asset_id,n_bytes as bytes,sha256,object_ref,version_id from asset
        where evidence_id=%s and verified_at is not null order by seq""",
        (eid,),
    ).fetchall()
    ring = {k: Trust(v, env.timeproof.started) for k, v in env.keys.items()}
    view = project(bytes(r["canonical_manifest"]), packet, items, ring)
    require(view["evidence_id"] == eid, 409, "RECEIPT_TARGET")
    return view


def rotation_check(legacy):
    raw, packet, items, ring = legacy
    old = ring["retired-1"]
    new = ring["current-2"]
    results = {}
    for name, trust in (
        ("original", ring),
        ("wrong", {"retired-1": Trust(new.public, old.start, old.stop)}),
        ("unknown", {"current-2": new}),
        ("uncertain", {"retired-1": Trust(old.public, old.start, uncertain=True)}),
    ):
        try:
            project(raw, packet, items, trust)
            results[name] = "VALID"
        except Problem as e:
            results[name] = e.code
    return results

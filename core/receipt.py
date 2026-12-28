"""Create the receipt only from the manifest's exact, ordered set of pinned versions."""

from uuid import uuid4

import rfc8785

from core.common import digest, now, require, utc, validate


def expected(m, rows):
    require(len(m["assets"]) == len(rows), 409, "OBJECT_SET")
    out = []
    for a, r in zip(m["assets"], rows, strict=True):
        require(
            (a["asset_id"], a["seq"], a["bytes"], a["sha256"])
            == (str(r["asset_id"]), r["seq"], r["n_bytes"], r["sha256"])
            and r["version_id"]
            and r["object_ref"],
            409,
            "OBJECT_MISMATCH",
        )
        out.append(
            dict(
                asset_id=a["asset_id"],
                object_ref=r["object_ref"],
                version_id=r["version_id"],
                sha256=a["sha256"],
                bytes=a["bytes"],
            )
        )
    return out


def prepare(tenant, m, objects, key):
    body = dict(
        tenant_id=tenant,
        receipt_id=str(uuid4()),
        evidence_id=m["evidence_id"],
        manifest_version=m["manifest_version"],
        manifest_sha256=digest(m),
        objects=objects,
        received_at=utc(now()),
        algorithm="Ed25519",
        key_id=key,
    )
    validate("ReceiptBody", body)
    return body, rfc8785.dumps(body)

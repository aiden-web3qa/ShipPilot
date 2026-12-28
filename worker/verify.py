"""Read outside transactions. Recheck the frozen set inside the final job lease."""

import base64
import hashlib
import json
from uuid import uuid4

import rfc8785
from psycopg.types.json import Jsonb

from core import audit, receipt
from core.common import Problem, digest, require
from core.uow import Context
from worker.claim import Queue


def snapshot(c, eid):
    r = c.execute("select * from evidence where evidence_id=%s for update", (eid,)).fetchone()
    require(r and r["integrity"] in ("VERIFYING", "SIGN_PENDING"), 409, "STALE_JOB")
    require(
        digest(r["manifest"]) == r["manifest_sha256"]
        and bytes(r["canonical_manifest"]) == rfc8785.dumps(r["manifest"]),
        409,
        "MANIFEST_MISMATCH",
    )
    assets = c.execute(
        "select * from asset where evidence_id=%s order by seq for update", (eid,)
    ).fetchall()
    return r, receipt.expected(r["manifest"], assets)


class Verifier:
    def __init__(self, dsn, tenant, storage, signer, key_id):
        self.queue = Queue(dsn, tenant)
        self.tenant = tenant
        self.store = storage
        self.signer = signer
        self.key_id = key_id
        self.report = []

    def once(self):
        q = self.queue
        job = q.claim("VERIFY", "worker-" + str(uuid4()), 120)
        if not job:
            return None
        eid = job["business_key"]
        ctx = Context(self.tenant, "receipt-worker", str(uuid4()))

        def publish(c, result, detail):
            c.execute(
                """insert into outbox(tenant_id,event_id,event_type,resource_id,version,scope,request_id)
            select tenant_id,%s,%s,%s,version,jsonb_build_object('station',station_id),%s from evidence where evidence_id=%s""",
                (uuid4(), result, eid, ctx.request_id, eid),
            )
            audit.append(c, ctx, result, eid, detail)

        failure = {"evidence": eid}
        try:
            with q.tx() as c:
                r, items = snapshot(c, eid)
            for item in items:
                failure = dict(evidence=eid, asset=item["asset_id"], version=item["version_id"])
                size = 0
                h = hashlib.sha256()
                try:
                    with self.store.path(item["object_ref"], item["version_id"]).open("rb") as f:
                        while chunk := f.read(1024 * 1024):
                            h.update(chunk)
                            size += len(chunk)
                except FileNotFoundError as e:
                    raise Problem(409, "OBJECT_MISSING") from e
                outcome = h.hexdigest() == item["sha256"] and size == item["bytes"]
                self.report.append(
                    dict(**failure, actual_sha256=h.hexdigest(), actual_bytes=size, ok=outcome)
                )
                require(outcome, 409, "READBACK_MISMATCH")
            with q.tx() as c:
                require(
                    c.execute(
                        "select 1 from job where job_id=%s and lease_epoch=%s and state='RUNNING' and lease_until>clock_timestamp() for update",
                        (job["job_id"], job["lease_epoch"]),
                    ).fetchone(),
                    409,
                    "STALE_JOB",
                )
                current, pinned = snapshot(c, eid)
                require(current["version"] == r["version"] and pinned == items, 409, "OBJECT_VERSION")
                saved = c.execute("select * from receipt where evidence_id=%s", (eid,)).fetchone()
                if not saved:
                    body, raw = receipt.prepare(self.tenant, r["manifest"], items, self.key_id)
                    c.execute(
                        """insert into receipt(tenant_id,receipt_id,evidence_id,manifest_sha256,canonical_body,key_id,frozen_version)
                    values(%s,%s,%s,%s,%s,%s,%s)""",
                        (
                            self.tenant,
                            body["receipt_id"],
                            eid,
                            r["manifest_sha256"],
                            raw,
                            self.key_id,
                            r["version"],
                        ),
                    )
                    c.execute("update evidence set integrity='SIGN_PENDING' where evidence_id=%s", (eid,))
                else:
                    raw = bytes(saved["canonical_body"])
                    body = json.loads(raw)
                    require(
                        body["objects"] == items
                        and body["key_id"] == self.key_id
                        and saved["frozen_version"] == r["version"]
                        and body["manifest_sha256"] == r["manifest_sha256"]
                        and body["tenant_id"] == self.tenant
                        and body["evidence_id"] == eid
                        and body["receipt_id"] == str(saved["receipt_id"])
                        and raw == rfc8785.dumps(body),
                        409,
                        "BODY_CHANGED",
                    )
            signature = self.signer.sign(raw)
            self.signer.public_key().verify(signature, raw)

            def success(c):
                latest, objects = snapshot(c, eid)
                require(
                    latest["version"] == r["version"]
                    and latest["manifest_sha256"] == r["manifest_sha256"]
                    and objects == items,
                    409,
                    "OBJECT_VERSION",
                )
                require(
                    c.execute(
                        """update receipt set signature_b64=%s,signed_at=clock_timestamp()
                    where evidence_id=%s and receipt_id=%s and canonical_body=%s and signature_b64 is null and frozen_version=%s""",
                        (base64.b64encode(signature).decode(), eid, body["receipt_id"], raw, r["version"]),
                    ).rowcount
                    == 1,
                    409,
                    "BODY_CHANGED",
                )
                c.execute("update asset set verified_at=clock_timestamp() where evidence_id=%s", (eid,))
                c.execute(
                    "update evidence set integrity='VERIFIED',version=version+1 where evidence_id=%s",
                    (eid,),
                )
                publish(
                    c,
                    "EVIDENCE_VERIFIED",
                    dict(receipt_id=body["receipt_id"], count=len(items), proof="SERVER_SIGNED"),
                )
                if self.store.abort_after_sign:
                    self.store.abort_after_sign = False
                    raise OSError("injected rollback")

            return q.finish(job, success)
        except Problem as exc:
            if exc.code == "STALE_JOB":
                return False
            failure.update(reason=exc.code)

            def quarantine(c):
                c.execute(
                    "update evidence set integrity='QUARANTINED',issue=%s where evidence_id=%s and integrity!='VERIFIED'",
                    (Jsonb(failure), eid),
                )
                publish(c, "EVIDENCE_QUARANTINED", failure)

            return q.finish(job, quarantine)
        except Exception:
            q.fail(job, "RETRY_READ_OR_SIGN")
            raise

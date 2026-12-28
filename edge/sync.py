"""Remote registration and receipt acceptance are separate from local sealing."""

import json

import httpx

from core.common import Problem, digest, now, require, utc
from edge.manifest import canonical
from edge.runtime import transaction
from edge.uploader import Client, Lease, backoff
from edge.verify import verify


def sync(path, boot, eid, http, headers, keys, run_job=None, faults=None):
    # If the final response was lost, replay the receipt check, never the upload.
    with transaction(path) as c:
        trusted = c.execute(
            """select s.body,t.packet,t.objects from transfer j join sealed_manifest s using(tenant,evidence_id)
         join trusted_receipt t using(tenant,evidence_id) join local_session l using(tenant,evidence_id)
         join station_state w on w.station=l.station where j.evidence_id=? and j.state='VERIFIED'
         and j.frozen=0 and w.boot_id=?""",
            (eid, boot),
        ).fetchone()
    if trusted:
        reply = http.get("/v1/evidence/" + eid, headers=headers())
        require(reply.is_success, reply.status_code, "REPLAY_DENIED")
        state = reply.json()
        packet = json.loads(trusted["packet"])
        require(state["integrity"] == "VERIFIED" and state["receipt"] == packet, 409, "RECEIPT_CHANGED")
        verify(packet, json.loads(trusted["body"]), "DEMO", json.loads(trusted["objects"]), keys)
        return state
    lease = Lease(path, eid, boot)
    transport = Client(http, headers, lease)
    if faults:
        transport.interrupt_at = faults.get("interrupt_at")
        transport.drop_complete = faults.get("drop_complete", False)
    delay = 0
    try:
        with transaction(path) as c:
            lease.guard(c)
            saved = c.execute(
                "select * from sealed_manifest join transfer using(tenant,evidence_id) where evidence_id=?",
                (eid,),
            ).fetchone()
            require(saved, 409, "NO_MANIFEST")
            m = json.loads(saved["body"])
            sha = saved["sha256"]
            require(
                m["evidence_id"] == eid
                and canonical(m) == saved["body"]
                and digest(m) == sha == saved["manifest_sha256"],
                409,
                "MANIFEST_MISMATCH",
            )
            binding = json.loads(saved["binding_json"])
            files = {
                r["asset_id"]: r["rel_path"]
                for r in c.execute(
                    "select * from local_asset where evidence_id=? and state='HASHED'", (eid,)
                )
            }
            require(set(files) == {a["asset_id"] for a in m["assets"]}, 409, "MISSING_MEDIA")
        data = transport.call("/v1/evidence", dict(manifest=m, manifest_sha256=sha, **binding), eid)
        require(data["manifest_sha256"] == sha and data["integrity"] != "QUARANTINED", 409, "QUARANTINED")
        with transaction(path) as c:
            lease.guard(c)
            c.execute("update transfer set state='UPLOADING' where evidence_id=?", (eid,))
        selected = [transport.send(a, sha, files[a["asset_id"]]) for a in m["assets"]]
        if run_job:
            run_job()
        data = transport.call("/v1/evidence/" + eid)
        require(data["manifest_sha256"] == sha and data["integrity"] != "QUARANTINED", 409, "QUARANTINED")
        packet = data["receipt"]
        if data["integrity"] == "VERIFIED":
            verify(packet, m, "DEMO", selected, keys)
        with transaction(path) as c:
            lease.guard(c)
            if data["integrity"] == "VERIFIED":
                c.execute(
                    "insert into trusted_receipt values('DEMO',?,?,?,?)",
                    (eid, json.dumps(packet), json.dumps(selected), utc(now())),
                )
            c.execute(
                "update transfer set state=?,receipt_ref=?,bound_version=? where evidence_id=?",
                (
                    data["integrity"],
                    packet["body"]["receipt_id"] if packet else None,
                    data["mapping_version"],
                    eid,
                ),
            )
        return data
    except (Problem, httpx.TransportError, OSError) as exc:
        code = exc.code if isinstance(exc, Problem) else type(exc).__name__
        with transaction(path) as c:
            if lease.active(c):
                attempts = c.execute(
                    "select count(*) from retry_log where evidence_id=?", (eid,)
                ).fetchone()[0]
                c.execute(
                    "insert into retry_log values(?,null,?,?,?)", (eid, lease.epoch, code, utc(now()))
                )
                if code in (
                    "SOURCE_CHANGED",
                    "QUARANTINED",
                    "OBJECT_NOT_UNIQUE",
                    "INVALID_SIGNATURE",
                    "UNTRUSTED_KEY",
                    "OBJECT_VERSION",
                    "RECEIPT_ASSET",
                    "RECEIPT_TARGET",
                    "MISSING_MEDIA",
                    "MANIFEST_MISMATCH",
                    "FileNotFoundError",
                ):
                    c.execute(
                        "update transfer set state='QUARANTINED',frozen=1,lease_owner=null where evidence_id=?",
                        (eid,),
                    )
                    c.execute("delete from transfer_lease where evidence_id=?", (eid,))
                else:
                    delay = backoff(attempts)
        raise
    finally:
        lease.release(delay)

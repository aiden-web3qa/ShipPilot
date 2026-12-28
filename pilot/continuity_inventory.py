"""H06. Compare immutable item identities and their material, not the head counts.

Call under the application's write barrier or in an isolated, idle generation.
No credentials, private keys, free text, scan contents, or customer addresses are
part of this projection. Internal identifiers are for the sealed baseline only.
"""

import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from hashlib import sha256
from zipfile import BadZipFile

import psycopg
import rfc8785
from cryptography.exceptions import InvalidSignature
from psycopg.rows import dict_row

from core.common import Problem, digest, require
from core.evidence.register import uuid_text
from edge.manifest import canonical
from edge.verify import verify
from pilot.persist_archive import hashfile, safe
from pilot.persist_edge import _quarantine_digest, _verify_sealed
from worker.bundle import verify as verify_zip

KINDS = ("orders", "cases", "evidence", "receipts", "assets", "holds", "exports", "edge")
_DAMAGED = (Problem, OSError, ValueError, TypeError, KeyError, IndexError, BadZipFile, InvalidSignature)


def _row(evidence_id="", station="", **data):
    return dict(evidence_id=evidence_id, station=station, corrupt=False, **data)


def _stamp(value):
    return value.isoformat() if value else None


def _orders(c, index):
    # Hash restricted fields and ordered child collections without copying plaintext to the index.
    for row in c.execute("""
        select order_id,source_version,shop_id,
          to_jsonb(o) as header,
          (select jsonb_agg(h order by h.version) from order_history h
            where h.tenant_id=o.tenant_id and h.order_id=o.order_id) history,
          (select jsonb_agg(p order by package_id) from parcel p
            where p.tenant_id=o.tenant_id and p.order_id=o.order_id) parcels,
          (select jsonb_agg(l order by package_line_id) from parcel_line l
            where l.tenant_id=o.tenant_id and l.order_id=o.order_id) lines
        from sale_order o where tenant_id='DEMO' order by order_id"""):
        index["orders"][row["order_id"]] = _row(
            shop=row["shop_id"],
            version=row["source_version"],
            versions=[x["version"] for x in row["history"] or []],
            package_ids=[p["package_id"] for p in row["parcels"] or []],
            sha256=digest(row),
        )
    for row in c.execute("""
        select return_id,order_id,version,status,kind,
          to_jsonb(r) as header,
          (select jsonb_agg(l order by package_line_id) from return_line l
            where l.tenant_id=r.tenant_id and l.return_id=r.return_id) lines
        from return_case r where tenant_id='DEMO' order by return_id"""):
        case = _row(
            order_id=row["order_id"],
            version=row["version"],
            status=row["status"],
            kind=row["kind"],
            sha256=digest(row),
        )
        case["corrupt"] = row["order_id"] not in index["orders"]
        index["cases"][row["return_id"]] = case


def _evidence(c, index):
    manifests = {}
    for row in c.execute("""
        select e.*,b.order_id,b.package_id,b.return_id,b.started_at,
          (select jsonb_agg(h order by h.mapping_version) from binding h
           where h.tenant_id=e.tenant_id and h.evidence_id=e.evidence_id) bindings,
          (select count(*) from binding h where h.tenant_id=e.tenant_id
           and h.evidence_id=e.evidence_id and h.ended_at is null) active_count
        from evidence e left join binding b on b.tenant_id=e.tenant_id and b.evidence_id=e.evidence_id
          and b.mapping_version=e.mapping_version and b.ended_at is null
        where e.tenant_id='DEMO' order by e.evidence_id"""):
        eid = str(row["evidence_id"])
        manifest = row["manifest"]
        item = _row(
            eid,
            row["station_id"],
            order_id=row["order_id"] or "",
            package_id=row["package_id"] or "",
            return_id=row["return_id"] or "",
            mapping_version=row["mapping_version"],
            binding_sha256=digest(row["bindings"]),
            corrected=any(
                x["ended_at"]
                and x["mapping_version"] < row["mapping_version"]
                and (x["order_id"], x["package_id"], x["return_id"])
                != (row["order_id"], row["package_id"], row["return_id"])
                for x in row["bindings"] or []
            ),
            binding_status=row["binding_status"],
            integrity=row["integrity"],
            version=row["version"],
            completeness=row["completeness"],
            manifest_sha256=row["manifest_sha256"],
            parent_id=str(row["parent_id"] or ""),
            purpose="",
            session_id="",
            receipt_id="",
        )
        index["evidence"][eid] = item
        try:
            require(
                canonical(manifest) == bytes(row["canonical_manifest"])
                and digest(manifest) == row["manifest_sha256"]
                and manifest["station_id"] == row["station_id"]
                and manifest["evidence_id"] == eid
                and manifest["local_ticket_id"] == row["local_ticket_id"],
                409,
                "MANIFEST",
            )
            item.update(purpose=manifest["purpose"], session_id=manifest["session_id"])
            manifests[eid] = manifest
            require(row["active_count"] == 1 and row["started_at"], 409, "BINDING")
            oid = item["order_id"]
            if item["binding_status"] == "BOUND":
                require(oid in index["orders"], 409, "ORDER")
            if item["package_id"]:
                require(item["package_id"] in index["orders"][oid]["package_ids"], 409, "PARCEL")
            if item["return_id"]:
                require(index["cases"][item["return_id"]]["order_id"] == oid, 409, "CASE")
        except _DAMAGED:
            item["corrupt"] = True
    return manifests


def _assets(env, c, index, manifests):
    by_evidence: dict[str, list[dict]] = defaultdict(list)
    for a in c.execute("""
        select asset_id,evidence_id,seq,role,n_bytes,sha256,object_ref,version_id,verified_at
        from asset where tenant_id='DEMO' order by evidence_id,seq"""):
        eid = str(a["evidence_id"])
        aid = str(a["asset_id"])
        parent = index["evidence"].get(eid, {})
        rows = by_evidence[eid]
        obj = dict(
            asset_id=aid,
            bytes=a["n_bytes"],
            sha256=a["sha256"],
            object_ref=a["object_ref"],
            version_id=a["version_id"],
        )
        item = _row(
            eid,
            parent.get("station", ""),
            seq=a["seq"],
            role=a["role"],
            verified=a["verified_at"] is not None,
            **obj,
        )
        index["assets"][aid] = item
        rows.append(obj)
        try:
            source = manifests[eid]["assets"][len(rows) - 1]
            require(
                all(item[k] == source[k] for k in ("asset_id", "seq", "role", "sha256", "bytes")),
                409,
                "METADATA",
            )
            if item["verified"] or parent["integrity"] == "VERIFIED" or a["object_ref"] or a["version_id"]:
                path = env.storage.path(a["object_ref"], a["version_id"])
                for node in (env.storage.root, path.parent.parent, path.parent, path):
                    safe(node)
                require(
                    path.is_file()
                    and path.stat().st_size == a["n_bytes"]
                    and hashfile(path) == a["sha256"],
                    409,
                    "OBJECT",
                )
            if parent["integrity"] == "VERIFIED" and not item["verified"]:
                item["corrupt"] = True
        except _DAMAGED:
            item["corrupt"] = True
    for eid, m in manifests.items():
        if len(by_evidence[eid]) != len(m["assets"]):
            index["evidence"][eid]["corrupt"] = True
    return by_evidence


def _receipts(env, c, index, manifests, objects):
    for r in c.execute("""select * from receipt where tenant_id='DEMO'
                            and signed_at is not null order by receipt_id"""):
        eid = str(r["evidence_id"])
        rid = str(r["receipt_id"])
        parent = index["evidence"].get(eid)
        raw = bytes(r["canonical_body"])
        row = _row(
            eid,
            parent["station"] if parent else "",
            manifest_sha256=r["manifest_sha256"],
            key_id=r["key_id"],
            fingerprint="",
            signed_at=_stamp(r["signed_at"]),
            body_sha256=sha256(raw).hexdigest(),
        )
        index["receipts"][rid] = row
        if parent:
            parent["receipt_id"] = rid
        try:
            body = json.loads(raw)
            require(
                parent
                and parent["integrity"] == "VERIFIED"
                and parent["manifest_sha256"] == r["manifest_sha256"]
                and rfc8785.dumps(body) == raw
                and body["receipt_id"] == rid
                and body["key_id"] == r["key_id"],
                409,
                "RECEIPT",
            )
            row["fingerprint"] = sha256(env.keys[r["key_id"]].public_bytes_raw()).hexdigest()
            verify(
                dict(body=body, signature_b64=r["signature_b64"]),
                manifests[eid],
                "DEMO",
                objects[eid],
                env.keys,
            )
        except _DAMAGED:
            row["corrupt"] = True
    for parent in index["evidence"].values():
        if parent["integrity"] == "VERIFIED" and not parent["receipt_id"]:
            parent["corrupt"] = True


def _holds(c, index):
    for h in c.execute("""select hold_id,evidence_id,opened_at,review_at,released_at,to_jsonb(h) body
                          from hold h where tenant_id='DEMO' order by hold_id"""):
        eid = str(h["evidence_id"])
        parent = index["evidence"].get(eid)
        item = _row(
            eid,
            parent["station"] if parent else "",
            opened_at=_stamp(h["opened_at"]),
            review_at=_stamp(h["review_at"]),
            active=h["released_at"] is None,
            released_at=_stamp(h["released_at"]),
            sha256=digest(
                {
                    **{k: v for k, v in h["body"].items() if k not in ("reason", "actor_id")},
                    "detail": h["body"]["reason"]
                    if h["body"]["actor_id"] == "replay:system"
                    else digest([h["body"]["actor_id"], h["body"]["reason"]]),
                }
            ),
        )
        item["corrupt"] = not parent
        index["holds"][str(h["hold_id"])] = item


def _exports(env, c, index):
    for job in c.execute("""select * from export_job where tenant_id='DEMO' order by export_id"""):
        entry = _row(
            return_id=job["return_id"],
            version=job["version"],
            status=job["status"],
            snapshot_id=str(job["snapshot_id"]),
            snapshot_sha256=digest(job["snapshot"]),
            output_ref=job["output_ref"],
            zip_sha256=job["zip_sha256"],
            evidence_ids=[],
            revoked=job["status"] in ("REVOKED", "EXPIRED"),
            expires_at=_stamp(job["expires_at"]),
        )
        index["exports"][str(job["export_id"])] = entry
        try:
            ids = [x["eid"] for x in job["snapshot"]["sources"]]
            require(
                len(set(ids)) == len(ids)
                and all(i in index["evidence"] for i in ids)
                and job["return_id"] in index["cases"]
                and job["snapshot"]["snapshot_id"] == entry["snapshot_id"],
                409,
                "SNAPSHOT",
            )
            entry["evidence_ids"] = sorted(ids)
            if len(ids) == 1:
                entry.update(evidence_id=ids[0], station=index["evidence"][ids[0]]["station"])
            if job["status"] in ("READY", "PREVIEW_ONLY") or job["zip_sha256"]:
                require(job["output_ref"], 409, "EXPORT_OUTPUT")
            if job["output_ref"]:
                location = env.exports.root / uuid_text(job["output_ref"])
                safe(env.exports.root)
                safe(location)
                for ext in ("pdf", "png"):
                    safe(location / (ext + ".sha256"))
                    entry[ext + "_sha256"] = sha256(env.exports.read(job, ext)).hexdigest()
                if job["zip_sha256"] or job["status"] == "READY":
                    manifest = verify_zip(env.exports.read(job, "zip"), env.exports.key.public_key())
                    require(manifest["snapshot_id"] == entry["snapshot_id"], 409, "EXPORT_TARGET")
        except _DAMAGED:
            entry["corrupt"] = True


def _edge(env, index):
    # A station may have an unacknowledged seal when the server has committed
    # its receipt. Require the reverse direction only for a trusted local ack.
    path = env.edge
    safe(path)
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("pragma query_only=on")
        db.execute("begin")
        for row in db.execute("""select l.*,s.data,m.body,m.sha256,t.state transfer_state,
              t.manifest_sha256,t.receipt_ref,r.packet,r.objects from local_session l
              left join session_meta s using(tenant,session_id)
              left join sealed_manifest m using(tenant,evidence_id)
              left join transfer t using(tenant,evidence_id)
              left join trusted_receipt r using(tenant,evidence_id)
              where l.tenant='DEMO' order by l.session_id"""):
            eid = row["evidence_id"]
            sid = row["session_id"]
            item = _row(
                eid,
                row["station"],
                session_id=sid,
                state=row["state"],
                purpose="",
                manifest_sha256=row["sha256"] or "",
                receipt_id=row["receipt_ref"] or "",
                transfer_state=row["transfer_state"] or "",
                verified=False,
                released=[],
            )
            index["edge"][sid] = item
            try:
                if row["state"] == "SEALED":
                    require(row["body"] and row["data"], 409, "EDGE_MANIFEST")
                    item["verified"] = _verify_sealed(env, db, row)
                    item["purpose"] = json.loads(row["body"])["purpose"]
                    item["released"] = [
                        r[0]
                        for r in db.execute(
                            "select asset_id from released_copy where tenant='DEMO' and evidence_id=? order by asset_id",
                            (eid,),
                        )
                    ]
                    parent = index["evidence"].get(eid)
                    if parent is not None:
                        require(
                            parent["session_id"] == sid
                            and parent["station"] == row["station"]
                            and parent["manifest_sha256"] == item["manifest_sha256"],
                            409,
                            "EDGE_LINK",
                        )
                    if item["verified"]:
                        require(parent and parent["receipt_id"] == item["receipt_id"], 409, "EDGE_RECEIPT")
                elif row["state"] == "QUARANTINED":
                    seals = db.execute(
                        """select derived from interrupted_capture join recovery_log
                        using(boot,station,evidence_id) where evidence_id=? and station=?
                        and reason='INTERRUPTION_INDEX'""",
                        (eid, row["station"]),
                    ).fetchall()
                    item["interruption"] = _quarantine_digest(env, db, eid)
                    require(len(seals) == 1 and seals[0][0] == item["interruption"], 409, "EDGE_QUARANTINE")
                else:
                    require(
                        row["state"] == "ABORTED" and not row["body"] and not row["transfer_state"],
                        409,
                        "EDGE_STATE",
                    )
            except _DAMAGED:
                item["corrupt"] = True


def inventory(env):
    """Return a deterministic, JSON-only inventory of the local DEMO tenant."""
    result: dict[str, dict] = {k: {} for k in KINDS}
    with psycopg.connect(env.owner, row_factory=dict_row) as c:
        c.execute("set transaction isolation level repeatable read, read only")
        c.execute("set local search_path=ship_p1,pg_catalog")
        c.execute("set local time zone 'UTC'")
        c.execute("select set_config('app.tenant_id','DEMO',true)")
        _orders(c, result)
        manifests = _evidence(c, result)
        objects = _assets(env, c, result, manifests)
        _receipts(env, c, result, manifests, objects)
        _holds(c, result)
        _exports(env, c, result)
        _edge(env, result)
    return result


def diff(expected, actual):
    """Enumerate every discrepancy, including invalid items present on both sides."""
    for inventory_map in (expected, actual):
        require(
            isinstance(inventory_map, dict)
            and set(inventory_map) == set(KINDS)
            and all(
                isinstance(group, dict)
                and all(isinstance(k, str) and k and isinstance(v, dict) for k, v in group.items())
                for group in inventory_map.values()
            ),
            409,
            "INVENTORY_FORMAT",
        )
    report = []
    for kind in KINDS:
        before, after = expected[kind], actual[kind]
        for key in sorted(set(before) | set(after)):
            original = before.get(key, {})
            observed = after.get(key, {})
            if key not in after:
                issue = "MISSING"
            elif key not in before:
                issue = "EXTRA"
            elif original.get("corrupt") or observed.get("corrupt"):
                issue = "CORRUPT"
            elif rfc8785.dumps(original) != rfc8785.dumps(observed):
                issue = "CHANGED"
            else:
                continue
            report.append(
                dict(
                    kind=kind,
                    id=key,
                    issue=issue,
                    evidence_id=original.get("evidence_id") or observed.get("evidence_id") or "",
                    station=original.get("station") or observed.get("station") or "",
                )
            )
    return report

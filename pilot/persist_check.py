"""Cross-check signed evidence and file generations against the authoritative rows."""

import json
import sqlite3
from contextlib import closing

import psycopg
import rfc8785
from psycopg.rows import dict_row

from core import audit
from core.common import digest, require
from edge.manifest import canonical
from edge.verify import verify
from pilot.persist_archive import hashfile, safe


def check_accounts(path, install=None):
    from pilot.persist_identity import check

    check(path, install)


def idle(env):
    with closing(sqlite3.connect(env.edge)) as c:
        require(
            not c.execute(
                "select 1 from local_session where state in ('STARTING','RECORDING','CLOSING')"
            ).fetchone(),
            409,
            "STATION_BUSY",
        )
    require(all(job.done() for _, job in list(env.supervisor.jobs.values())), 409, "STATION_BUSY")


def close_permits(owner):
    # Process-local bearer credentials are new each boot. Grants from a restored
    # database must not authorize a download or a destruction on the new branch.
    with psycopg.connect(owner) as c:
        c.execute("set local search_path=ship_p1,pg_catalog")
        c.execute("update access_grant set revoked_at=clock_timestamp() where revoked_at is null")
        c.execute("update release_permit set state='REVOKED' where state in ('ISSUED','CONFIRMED')")
        c.execute("update shift_ticket set revoked_at=clock_timestamp() where revoked_at is null")


def crosscheck(env):
    from pilot import persist_edge, persist_pg

    counters = persist_edge.verify(env)
    schema = persist_pg.verify(env.owner)
    rows = audit.audit_rows(env.dsns["inspector"], "DEMO")
    anchors = sorted(env.vault.glob("*.json"))
    last = json.loads(anchors[-1].read_bytes()) if anchors else None
    ledger = audit.validate_chain(rows, last, env.anchor_sign.public_key(), "DEMO")
    with psycopg.connect(env.owner, row_factory=dict_row) as c:
        c.execute("set local search_path=ship_p1,pg_catalog")
        c.execute("select set_config('app.tenant_id','DEMO',true)")
        anchor = c.execute(
            "select max(chain_seq) as pinned from anchor where tenant_id='DEMO' and chain_id='main'"
        ).fetchone()
        require(anchor and (anchor["pinned"] or 0) <= ledger["anchored"], 409, "MISSING_ANCHOR")
        head = c.execute(
            "select chain_seq,row_hash from chain_head where tenant_id='DEMO' and chain_id='main'"
        ).fetchone()
        require(
            (not rows and not head)
            or (head and len(rows) == head["chain_seq"] and head["row_hash"] == ledger["head"]),
            409,
            "AUDIT_HEAD",
        )
        count = c.execute("""select (select count(*) from sale_order where tenant_id='DEMO') orders,
            (select count(*) from return_case where tenant_id='DEMO') cases,
            (select count(*) from evidence where tenant_id='DEMO') evidence,
            (select count(*) from receipt where tenant_id='DEMO' and signed_at is not null) receipts,
            (select count(*) from hold where tenant_id='DEMO' and released_at is null) holds""").fetchone()
        for item in c.execute(
            "select object_ref,version_id,n_bytes,sha256 from asset where object_ref is not null and tenant_id='DEMO'"
        ):
            path = env.storage.path(item["object_ref"], item["version_id"])
            safe(path)
            require(
                path.is_file()
                and path.stat().st_size == item["n_bytes"]
                and hashfile(path) == item["sha256"],
                409,
                "OBJECT_DAMAGED",
            )
        with closing(sqlite3.connect(env.edge)) as db:
            outstanding = set(
                db.execute("""select evidence_id,receipt_ref,manifest_sha256 from transfer
                where tenant='DEMO' and state='VERIFIED'""").fetchall()
            )
        for e in c.execute(
            """select e.*,r.receipt_id,r.canonical_body,r.signature_b64 from evidence e left join receipt r using(tenant_id,evidence_id) where e.tenant_id='DEMO'"""
        ).fetchall():
            m = e["manifest"]
            require(
                canonical(m) == bytes(e["canonical_manifest"]) and digest(m) == e["manifest_sha256"],
                409,
                "BAD_MANIFEST",
            )
            if e["signature_b64"]:
                body = json.loads(bytes(e["canonical_body"]))
                require(
                    rfc8785.dumps(body) == bytes(e["canonical_body"])
                    and body["receipt_id"] == str(e["receipt_id"]),
                    409,
                    "BAD_RECEIPT",
                )
                items = c.execute(
                    """select asset_id::text as asset_id,n_bytes as bytes,sha256,object_ref,version_id from asset where tenant_id='DEMO' and evidence_id=%s and verified_at is not null order by seq""",
                    (e["evidence_id"],),
                ).fetchall()
                verify(dict(body=body, signature_b64=e["signature_b64"]), m, "DEMO", items, env.keys)
                outstanding.discard((str(e["evidence_id"]), str(e["receipt_id"]), e["manifest_sha256"]))
            else:
                require(e["integrity"] != "VERIFIED", 409, "UNSIGNED")
        require(not outstanding, 409, "ORPHAN_RECEIPT")
        from phase3.timeproof import source, validate_stored

        for proof in c.execute(
            "select * from p3_timeproof where tenant_id='DEMO' and state='VERIFIED_SIMULATION'"
        ).fetchall():
            validate_stored(env, proof, source(c, env, proof["source_id"]))
        for job in c.execute(
            "select status,output_ref,zip_sha256 from export_job where output_ref is not null and tenant_id='DEMO'"
        ).fetchall():
            require(job["status"] != "READY" or job["zip_sha256"], 409, "CORRUPT_OUTPUT")
            for ext in ("zip", "pdf", "png") if job["zip_sha256"] else ("pdf", "png"):
                env.exports.read(job, ext)
    return dict(
        **(count or {}),
        **({"samples": schema["samples"]} if "samples" in schema else {}),
        **({"advice": schema["advice"]} if "advice" in schema else {}),
        **({"dossier": schema["dossier"]} if "dossier" in schema else {}),
        **({"trade": schema["trade"]} if "trade" in schema else {}),
        version=schema["version"],
        edge=counters,
        audit=len(rows),
        head=ledger["head"],
        anchored=ledger["anchored"],
    )


def comparable(state):
    return (
        ({"samples": state["samples"]} if "samples" in state else {})
        | ({"advice": state["advice"]} if "advice" in state else {})
        | ({"dossier": state["dossier"]} if "dossier" in state else {})
        | ({"trade": state["trade"]} if "trade" in state else {})
        | {
            k: state[k]
            for k in ("orders", "cases", "evidence", "receipts", "holds", "audit", "head", "anchored")
        }
    )

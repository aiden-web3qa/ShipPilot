"""Offline restore support. The target never imports a lab installer, grants logins or starts workers."""

from datetime import datetime
from hashlib import sha256

import psycopg
from psycopg import sql

from core.common import require
from core.db import ROOT

# Only the SQL scripts from this local build may execute. An archive cannot add file paths.
SCRIPTS = {
    "p2_task": "p2_tasks",
    "p2_rel_scope": "p2_relations",
    "p2_vector": "p2_vision",
    "p3_label_frame": "p3_labels",
    "p3_shadow_gate": "p3_shadow",
    "p3_timeproof": "p3_timeproof",
    "p3_cursor": "p3_migration",
}


def scripts(tables):
    return {
        name: (ROOT / "db/pg" / (name + ".sql")).read_text("utf8")
        for name in [*(f"{i:03d}" for i in range(1, 7)), *(v for k, v in SCRIPTS.items() if k in tables)]
    }


def schema(tables):
    return {k: sha256(v.encode()).hexdigest() for k, v in scripts(tables).items()}


def extend(dsn, tables):
    for name, ddl in scripts(tables).items():
        if name.startswith("p"):
            with psycopg.connect(dsn, autocommit=True) as c:
                c.execute("set search_path=ship_p1,pg_catalog")
                if ddl.startswith("BEGIN;"):
                    c.execute(ddl)
                else:
                    with c.transaction():
                        c.execute(ddl)


def columns(c, table):
    return [
        k[0]
        for k in c.execute(
            """select attname from pg_attribute where attrelid=%s::regclass and attnum>0
               and not attisdropped and attgenerated='' order by attnum""",
            (table,),
        )
    ]


def identities(c):
    return c.execute(
        """select t.relname,a.attname,pg_get_serial_sequence(t.oid::regclass::text,a.attname)
        from pg_class t join pg_attribute a on a.attrelid=t.oid
        where t.relnamespace='ship_p1'::regnamespace and t.relkind='r' and a.attidentity<>''"""
    ).fetchall()


def sequence_floor(c):
    # Do not reuse a value from a rolled-back transaction or the later audit journal.
    result = {}
    for table, col, seq in identities(c):
        q = sql.SQL("select last_value+is_called::int from {}").format(sql.Identifier(*seq.split(".")))
        result[table + "." + col] = str(c.execute(q).fetchone()[0])
    return result


def reset_sequences(c, snapshot, log):
    restored = {}
    for table, col, seq in identities(c):
        name = table + "." + col
        floor = max(int(x.get("next", {}).get(name, "1")) for x in (snapshot, log))
        statement = sql.SQL("select setval(%s::regclass,greatest(coalesce(max({})+1,1),%s),false) from {}")
        result = c.execute(
            statement.format(sql.Identifier(col), sql.Identifier(table)), (seq, floor)
        ).fetchone()
        restored[name] = str(result[0])
    return restored


def archive(env, tables):
    if "p3_timeproof" not in tables:
        return {}
    raw, packet, items, ring = env.timeproof.legacy
    # Synthetic v1 material lives in memory in the lab. Preserve only public certificate material.
    return dict(
        legacy=dict(
            raw=raw.hex(),
            packet=packet,
            items=items,
            keys={
                name: dict(
                    key=t.public.public_bytes_raw().hex(),
                    start=t.start.isoformat(),
                    stop=t.stop.isoformat() if t.stop else None,
                    revoked=t.revoked.isoformat() if t.revoked else None,
                    uncertain=t.uncertain,
                )
                for name, t in ring.items()
            },
        ),
        tsa=env.timeproof.tsa.status(),
    )


def restrictions(c, tables):
    data = {}
    if "p2_sample_withdrawal" in tables:
        data["withdrawn"] = c.execute(
            "select tenant_id,shop_id,batch_id,sample_id,withdrawn_at::text from p2_sample_withdrawal"
        ).fetchall()
    if "p2_rel_scope" in tables:
        data["graphs"] = c.execute(
            "select tenant_id,shop_id,dataset,generation,key_id from p2_rel_scope"
        ).fetchall()
    if "p3_label_frame" in tables:
        data["labels"] = c.execute(
            """select tenant_id,shop_id,asset_id,source_version,source_hash,revision,state from p3_label_frame
            where authorized and state <> 'WITHDRAWN'"""
        ).fetchall()
    return data


def isolate(c, tables, log):
    counts: dict[str, int] = {}
    if "p2_task" in tables:
        counts["manual_tasks"] = c.execute(
            """update p2_task set status='MANUAL',revision=revision+1,decided_at=clock_timestamp(),
            deadline_at=null,reason='RECOVERY_ISOLATION' where status='PENDING'"""
        ).rowcount
        counts["stopped_deliveries"] = c.execute("delete from p2_delivery").rowcount
    if "p2_sample_withdrawal" in tables:
        for row in log["withdrawn"]:
            c.execute("insert into p2_sample_withdrawal values(%s,%s,%s,%s,%s) on conflict do nothing", row)
        counts["withdrawn_vectors"] = c.execute(
            """delete from p2_vector v using p2_sample_withdrawal w
            where (v.tenant_id,v.shop_id,v.batch_id,v.sample_id)=(w.tenant_id,w.shop_id,w.batch_id,w.sample_id)
            and v.kind='batch'"""
        ).rowcount
        counts["invalidated"] = c.execute(
            """update p2_comparison v set invalidated_at=w.withdrawn_at from p2_sample_withdrawal w
            where (v.tenant_id,v.shop_id,v.batch_id)=(w.tenant_id,w.shop_id,w.batch_id)
            and w.sample_id=any(v.uses_samples) and v.invalidated_at is null"""
        ).rowcount
    if "p3_cursor" in tables:
        counts["stopped_projections"] = c.execute(
            "update p3_cursor set enabled=false,revision=revision+1 where enabled"
        ).rowcount
        c.execute("delete from p3_projection")
        c.execute("delete from p3_rollout")
    if "p2_rel_scope" in tables:
        # A retraction, key rotation or unknown generation invalidates the entire derived scope.
        # No alias secrets survive a lab restore. Do not reopen a partial historical graph.
        allowed = {tuple(x) for x in log["graphs"]}
        counts["revoked_graphs"] = 0
        for row in c.execute(
            "select tenant_id,shop_id,dataset,generation,key_id from p2_rel_scope"
        ).fetchall():
            if row not in allowed:
                c.execute("delete from p2_rel_node where (tenant_id,shop_id,dataset)=(%s,%s,%s)", row[:3])
                counts["revoked_graphs"] += 1
        c.execute("delete from p2_rel_checkpoint")
        c.execute("delete from p2_rel_alias")
    if "p3_label_frame" in tables:
        c.execute("update p3_label_policy set enabled=false,revision=revision+1 where enabled")
        c.execute("delete from p3_label_hints")
        c.execute("delete from p3_label_op")
        live = {tuple(x[:3]): tuple(x[3:]) for x in log["labels"]}
        counts["restricted_frames"] = 0
        for row in c.execute(
            """select tenant_id,shop_id,asset_id,source_version,source_hash,revision,state
               from p3_label_frame where authorized and state <> 'WITHDRAWN'"""
        ).fetchall():
            actual = live.get(row[:3])
            if actual != row[3:]:
                c.execute(
                    """update p3_label_frame set state=%s,authorized=false,revision=greatest(revision,%s)+1
                    where (tenant_id,shop_id,asset_id)=(%s,%s,%s)""",
                    ("HELD" if actual else "WITHDRAWN", actual[2] if actual else row[5], *row[:3]),
                )
                counts["restricted_frames"] += 1
    if "p3_shadow_gate" in tables:
        counts["stopped_shadow"] = c.execute(
            "update p3_shadow_gate set mode='RULE',revision=revision+1 where mode='SHADOW'"
        ).rowcount
        c.execute("delete from p3_shadow_command")
    if "p3_timeproof" in tables:
        counts["stopped_tsa"] = c.execute(
            """update p3_timeproof set state='TSA_PENDING',lease=null,leased_until=null,
              reason='RECOVERY_ISOLATION' where state='QUEUED'"""
        ).rowcount
    return counts


def verify_timeproof(c, archive, receipts):
    from cryptography import x509
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    from phase3.timeproof_legacy import DEMO_ID, Trust, project
    from phase3.timeproof_tsa import Verifier

    old = archive["legacy"]
    ring = {
        k: Trust(
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(v["key"])),
            datetime.fromisoformat(v["start"]),
            datetime.fromisoformat(v["stop"]) if v["stop"] else None,
            datetime.fromisoformat(v["revoked"]) if v["revoked"] else None,
            v["uncertain"],
        )
        for k, v in old["keys"].items()
    }
    legacy = project(bytes.fromhex(old["raw"]), old["packet"], old["items"], ring)
    count = 0
    for source, eid, rid, version, digest, query, response, issuer, root, crl, meta in c.execute(
        """select source_id,evidence_id::text,receipt_id::text,manifest_version,digest,query_der,
        response_der,issuer_der,root_der,crl_der,verification from p3_timeproof where state='VERIFIED_SIMULATION'"""
    ):
        row = legacy if source == DEMO_ID else receipts.get(source)
        require(
            row
            and (eid, rid, version, digest)
            == (row["evidence_id"], row["receipt_id"], row["manifest_version"], row["manifest_sha256"]),
            409,
            "PROOF_TARGET",
        )
        verifier = Verifier(
            x509.load_der_x509_certificate(root),
            x509.load_der_x509_certificate(issuer),
            x509.load_der_x509_crl(crl),
        )
        require(verifier.status() == archive["tsa"], 409, "TRUST_ARCHIVE_CHANGED")
        checked = verifier.verify(query, response, digest, datetime.fromisoformat(row["received_at"]))
        require(
            {k: v for k, v in checked.items() if k != "verified_at"}
            == {k: v for k, v in meta.items() if k != "verified_at"},
            409,
            "PROOF_CHANGED",
        )
        count += 1
    return count

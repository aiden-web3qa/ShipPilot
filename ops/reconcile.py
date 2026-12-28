"""Isolated restore exercise. No in-place restore. Dependencies must match the signed backup."""

import json
import shutil
import sqlite3

import psycopg
import rfc8785
from psycopg import sql
from psycopg.rows import dict_row

from core import audit
from core.common import now, require, utc
from core.db import ROOT, fresh_database
from edge.seal import fingerprint
from phase3 import recovery
from worker.bundle import sha


def write(folder, d, key):
    raw = rfc8785.dumps(d)
    (folder / "record.json").write_bytes(raw)
    (folder / "record.sig").write_bytes(key.sign(raw))


def signed(folder, pk):
    require((folder / "record.sig").is_file(), 503, "NO_INDEPENDENT_RECORD")
    raw = (folder / "record.json").read_bytes()
    pk.verify((folder / "record.sig").read_bytes(), raw)
    return json.loads(raw)


def compare(root, items):
    errors = []
    for item in items:
        path = root / item["file"]
        if not path.resolve().is_relative_to(root.resolve()) or not path.is_file() or path.is_symlink():
            why = "MISSING"
        elif fingerprint(path) != (item["size"], item["sha256"]):
            why = "CONTENT_MISMATCH"
        else:
            continue
        errors.append(dict(evidence_id=item["evidence_id"], asset_id=item["asset_id"], reason=why))
    return errors


def tables(c):
    return [
        a[0]
        for a in c.execute(
            """select relname from pg_class where relnamespace='ship_p1'::regnamespace and relkind='r' order by oid"""
        )
    ]


def assets(c):
    return [
        dict(
            evidence_id=str(eid),
            asset_id=str(aid),
            file=str(ref) + "/versions/" + str(v),
            size=size,
            sha256=h,
        )
        for eid, aid, ref, v, size, h in c.execute(
            "select evidence_id,asset_id,object_ref,version_id,n_bytes,sha256 from asset where verified_at is not null order by evidence_id,asset_id"
        )
    ]


def backup(env, dest):
    from contextlib import closing

    dest.mkdir(mode=0o700)
    at = utc(now())
    with psycopg.connect(env.owner) as c:
        c.execute("set transaction isolation level repeatable read, read only")
        c.execute("set local search_path=ship_p1,pg_catalog")
        data = dict(
            at=at,
            tables=tables(c),
            assets=assets(c),
            evaluations=[
                [a, b, str(e)]
                for a, b, e in c.execute(
                    "select tenant_id,return_id,latest_eval_id from return_case where latest_eval_id is not null"
                )
            ],
        )
        data.update(
            schema=recovery.schema(data["tables"]),
            next=recovery.sequence_floor(c),
            public=recovery.archive(env, data["tables"]),
            columns={table: recovery.columns(c, table) for table in data["tables"]},
        )
        for table in data["tables"]:
            cols = [
                sql.Identifier(col) if col != "latest_eval_id" else sql.SQL("null::uuid")
                for col in data["columns"][table]
            ]
            cmd = sql.SQL("COPY (select {} from {}) TO STDOUT (FORMAT BINARY)").format(
                sql.SQL(",").join(cols), sql.Identifier(table)
            )
            with c.cursor().copy(cmd) as cp, (dest / (table + ".bin")).open("wb") as f:
                for block in cp:
                    f.write(block)
    with (
        closing(sqlite3.connect(env.edge)) as src,
        closing(sqlite3.connect(dest / "edge.sqlite3")) as target,
    ):
        src.backup(target)
    for name, folder in [
        ("objects", env.storage.root),
        ("packages", env.exports.root),
        ("recordings", env.root / "recordings"),
        ("config", ROOT / "config"),
        ("anchors", env.vault),
    ]:
        if folder.exists():
            shutil.copytree(folder, dest / name)
    data["keys"] = {k: v.public_bytes_raw().hex() for k, v in env.keys.items()}
    data["keys"]["export"] = env.exports.key.public_key().public_bytes_raw().hex()
    data["files"] = {
        p.relative_to(dest).as_posix(): list(fingerprint(p)) for p in dest.rglob("*") if p.is_file()
    }
    write(dest, data, env.anchor_sign)
    return at


def ledger(env, dest):
    dest.mkdir(mode=0o700)
    with psycopg.connect(env.owner) as c:
        c.execute("set transaction isolation level repeatable read, read only")
        c.execute("set local search_path=ship_p1,pg_catalog")
        # The independent journal also contains the canonical audit tail. Never rewrite prior audit rows.
        journal = c.execute(
            "select log_id,chain_seq,created_at::text,encode(canonical_body,'hex'),prev_hash,row_hash from audit_log where tenant_id='DEMO' order by chain_seq"
        ).fetchall()
        data = dict(
            journal=journal,
            next=recovery.sequence_floor(c),
            restricted=recovery.restrictions(c, tables(c)),
            tsa=env.timeproof.tsa.status() if "p3_timeproof" in tables(c) else None,
            anchors=[json.loads(p.read_bytes()) for p in sorted(env.vault.glob("*.json"))],
            rights=c.execute(
                "select tenant_id,actor_id,role_code,warehouse_id,shop_id,expires_at::text from role_scope where revoked_at is null and expires_at>clock_timestamp()"
            ).fetchall(),
            notices=c.execute(
                "select tenant_id,delivery_id::text,recipient_ref,owner_id,due_at::text,notice_ref,notified_at::text from correction"
            ).fetchall(),
            at=utc(now()),
            holds=c.execute(
                "select tenant_id,hold_id::text,evidence_id::text,reason,actor_id,opened_at::text,review_at::text from hold where released_at is null"
            ).fetchall(),
            revoked=c.execute(
                "select tenant_id,export_id::text from export_job where status in ('REVOKED','EXPIRED')"
            ).fetchall(),
            corrections=c.execute(
                "select tenant_id,delivery_id::text from delivery where correction_due"
            ).fetchall(),
            signed_receipts=c.execute(
                """select evidence_id::text,receipt_id::text,manifest_sha256 from receipt
                where tenant_id='DEMO' and signed_at is not null order by evidence_id"""
            ).fetchall(),
            released=c.execute(
                "select tenant_id,evidence_id::text,asset_id::text from asset where verified_at is not null"
            ).fetchall(),
            head=c.execute(
                "select chain_seq,row_hash from chain_head where tenant_id='DEMO' and chain_id='main'"
            ).fetchone(),
        )
    with sqlite3.connect(env.edge) as edge:
        data["removed"] = edge.execute("select evidence_id,asset_id from released_copy").fetchall()
    write(dest, data, env.anchor_sign)


def restore(backup, book, pk, dsn, dest):
    from contextlib import closing

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    from edge.verify import verify
    from worker.bundle import verify as verify_zip

    log = signed(book, pk)
    s = signed(backup, pk)
    require(log["at"] >= s["at"] and not dest.exists(), 409, "RECOVERY_ORDER")
    for file, expected in s["files"].items():
        path = backup / file
        require(
            path.resolve().is_relative_to(backup.resolve())
            and not path.is_symlink()
            and list(fingerprint(path)) == expected,
            409,
            "BACKUP_DAMAGED",
        )
    # Only an empty, dedicated target passes fresh_database.
    if "schema" in s:
        require(s["schema"] == recovery.schema(s["tables"]), 409, "SCHEMA_CHANGED")
    else:
        require(not any(t.startswith(("p2_", "p3_")) for t in s["tables"]), 409, "MISSING_VERSION")
    if "p3_timeproof" in s["tables"]:
        require(s["public"]["tsa"] == log.get("tsa"), 409, "TRUST_ARCHIVE_CHANGED")
    fresh_database(dsn)
    recovery.extend(dsn, s["tables"])
    dest.mkdir(mode=0o700)
    for file in s["files"]:
        if file in {table + ".bin" for table in s["tables"]}:
            continue
        target = dest / file
        target.parent.mkdir(exist_ok=True, parents=True)
        shutil.copy2(backup / file, target)
    with psycopg.connect(dsn) as c:
        c.execute("set local search_path=ship_p1,pg_catalog")
        require(sorted(tables(c)) == sorted(s["tables"]), 409, "SCHEMA_CHANGED")
        for table in s["tables"]:
            cols = recovery.columns(c, table)
            if "columns" in s:
                require(cols == s["columns"][table], 409, "SCHEMA_CHANGED")
            cmd = sql.SQL("copy {} ({}) from stdin (format binary)").format(
                sql.Identifier(table), sql.SQL(",").join(map(sql.Identifier, cols))
            )
            with c.cursor().copy(cmd) as cp:
                with (backup / (table + ".bin")).open("rb") as f:
                    while chunk := f.read(65536):
                        cp.write(chunk)
        for lid, seq, created, raw, prev, current in log["journal"]:
            body = bytes.fromhex(raw)
            v = json.loads(body)
            c.execute(
                """insert into audit_log values('DEMO',%s,'main',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
             on conflict(tenant_id,chain_id,chain_seq) do nothing""",
                (
                    lid,
                    seq,
                    v["action"],
                    v["actor_id"],
                    v["resource_id"],
                    v["request_id"],
                    v["command_id"],
                    created,
                    body,
                    prev,
                    current,
                ),
            )
        if log["head"]:
            c.execute(
                "update chain_head set chain_seq=%s,row_hash=%s where tenant_id='DEMO' and chain_id='main'",
                log["head"],
            )
        next_ids = recovery.reset_sequences(c, s, log)
        isolated = recovery.isolate(c, s["tables"], log.get("restricted", {}))
        c.execute(
            "update service_gate set write_enabled=false,workers_enabled=false,recycle_enabled=false,read_enabled=false,submission_enabled=false,revision=revision+1,reason='RECOVERY_ISOLATION'"
        )
        for t, r, e in s["evaluations"]:
            c.execute(
                "update return_case set latest_eval_id=%s where tenant_id=%s and return_id=%s", (e, t, r)
            )
        scope_expiry = {tuple(a[:5]): a[5] for a in log["rights"]}
        lost = 0
        for scope in c.execute(
            "select tenant_id,actor_id,role_code,warehouse_id,shop_id from role_scope where revoked_at is null"
        ).fetchall():
            expiry = scope_expiry.get(scope)
            lost += int(expiry is None)
            c.execute(
                """update role_scope set revoked_at=case when %s::timestamptz is null then clock_timestamp() end,
                       expires_at=least(expires_at,%s::timestamptz)
                       where (tenant_id,actor_id,role_code,warehouse_id,shop_id)=(%s,%s,%s,%s,%s)""",
                (expiry, expiry, *scope),
            )
        c.execute("update shift_ticket set revoked_at=clock_timestamp() where revoked_at is null")
        c.execute("update export_approval set revoked_at=clock_timestamp() where revoked_at is null")
        c.execute("update access_grant set revoked_at=clock_timestamp() where revoked_at is null")
        c.execute("update read_lease set closed_at=clock_timestamp() where closed_at is null")
        c.execute("update release_permit set state='REVOKED' where state in ('ISSUED','CONFIRMED')")
        c.execute(
            "update job set state='WAIT',lease_epoch=lease_epoch+1,lease_owner=null,lease_until=null where state='RUNNING'"
        )
        c.execute("delete from feed_snapshot")
        c.execute("delete from return_page")
        missing = []
        for a in log["holds"]:
            if not c.execute(
                "select 1 from evidence where tenant_id=%s and evidence_id=%s", (a[0], a[2])
            ).fetchone():
                missing.append(a[2])
                continue
            if c.execute(
                "insert into hold values(%s,%s,%s,%s,%s,%s,%s,null,null) on conflict do nothing", a
            ).rowcount:
                c.execute(
                    "update evidence set version=version+1 where tenant_id=%s and evidence_id=%s",
                    (a[0], a[2]),
                )
        for a in log["revoked"]:
            c.execute(
                "update export_job set status='REVOKED',version=version+1 where tenant_id=%s and export_id=%s and status<>'REVOKED'",
                a,
            )
        for a in log["corrections"]:
            c.execute("update delivery set correction_due=true where tenant_id=%s and delivery_id=%s", a)
        for note in log["notices"]:
            if not c.execute(
                "select 1 from delivery where tenant_id=%s and delivery_id=%s", note[:2]
            ).fetchone():
                missing.append(note[1])
                continue
            c.execute(
                """insert into correction values(%s,%s,%s,%s,%s,%s,%s)
              on conflict(tenant_id,delivery_id) do update set notice_ref=excluded.notice_ref,notified_at=excluded.notified_at""",
                note,
            )
        index = assets(c)
        require(index == s["assets"], 409, "OBJECT_INDEX_CHANGED")
        issues = compare(dest / "objects", index)
        by_id = {(i["evidence_id"], i["asset_id"]): i for i in index}
        removed = {tuple(v) for v in log["removed"]}
        known = {(e[1], e[2]) for e in log["released"]}
        for eid, aid in sorted(known - by_id.keys()):
            issues.append(dict(evidence_id=eid, asset_id=aid, reason="AFTER_RECOVERY_POINT"))
        with closing(sqlite3.connect(dest / "edge.sqlite3")) as local:
            rows = local.execute(
                "select evidence_id,asset_id,rel_path,file_size,sha256 from local_asset where state='HASHED'"
            ).fetchall()
            for e, a, path, size, h in rows:
                if (e, a) in removed or (e, a) not in known:
                    issues.append(dict(evidence_id=e, asset_id=a, reason="RESTRICTED_OR_PENDING"))
                    continue
                issues.extend(
                    compare(dest, [dict(file=path, evidence_id=e, asset_id=a, size=size, sha256=h)])
                )
        keys = {k: Ed25519PublicKey.from_public_bytes(bytes.fromhex(v)) for k, v in s["keys"].items()}
        signed_count = 0
        receipts = {}
        crossed = []
        for raw, sig, m, canonical, eid, rid, manifest_hash, key_id in c.execute(
            """select canonical_body,signature_b64,manifest,canonical_manifest,evidence_id::text,receipt_id::text,
                e.manifest_sha256,r.key_id from receipt r join evidence e using(tenant_id,evidence_id)
                where signed_at is not null"""
        ):
            b = json.loads(bytes(raw))
            require(
                bytes(raw) == rfc8785.dumps(b)
                and bytes(canonical) == rfc8785.dumps(m)
                and (eid, rid, manifest_hash, key_id)
                == (b["evidence_id"], b["receipt_id"], b["manifest_sha256"], b["key_id"]),
                409,
                "RECEIPT_TARGET",
            )
            verify(dict(body=b, signature_b64=sig), m, "DEMO", b["objects"], keys)
            receipts[b["evidence_id"]] = b
            for obj in b["objects"]:
                i = by_id.get((b["evidence_id"], obj["asset_id"]))
                if (
                    not i
                    or i["file"] != obj["object_ref"] + "/versions/" + obj["version_id"]
                    or i["sha256"] != obj["sha256"]
                    or i["size"] != obj["bytes"]
                ):
                    crossed.append(
                        dict(evidence_id=b["evidence_id"], asset_id=obj["asset_id"], reason="WRONG_OBJECT")
                    )
            signed_count += 1
        issues.extend(crossed)
        blocked = {d["evidence_id"] for d in issues}
        unavailable = []
        for eid, rid, digest in log.get("signed_receipts", []):
            b = receipts.get(eid)
            if not b or (rid, digest) != (b["receipt_id"], b["manifest_sha256"]):
                blocked.add(eid)
                issues.append(dict(evidence_id=eid, asset_id=None, reason="RECEIPT_NOT_RESTORED"))
            if eid in blocked:
                unavailable.append(rid)
        if issues or missing:
            c.execute("update export_job set status='REVOKED',version=version+1 where status='READY'")
        proofs = 0
        if "p3_timeproof" in s["tables"]:
            proofs = recovery.verify_timeproof(c, s["public"], receipts)
        packages = 0
        for ref, h in c.execute(
            "select output_ref,zip_sha256 from export_job where zip_sha256 is not null"
        ):
            raw = (dest / "packages" / ref / "archive.zip").read_bytes()
            require(sha(raw) == h, 409, "PACKAGE_CHANGED")
            verify_zip(raw, keys["export"])
            packages += 1
        with c.cursor(row_factory=dict_row) as cur:
            rows = cur.execute(
                "select * from audit_log where tenant_id='DEMO' order by chain_seq"
            ).fetchall()
        check = audit.validate_chain(rows, None, None, "DEMO")
        anchored = 0
        for path in (dest / "anchors").glob("*.json"):
            anchor = json.loads(path.read_bytes())
            anchored = max(anchored, audit.validate_chain(rows, anchor, pk, "DEMO")["anchored"])
        for anchor in log.get("anchors", []):
            anchored = max(anchored, audit.validate_chain(rows, anchor, pk, "DEMO")["anchored"])
        return dict(
            checked=len(index),
            next_ids=next_ids,
            stopped=isolated,
            timeproofs=proofs,
            packages=packages,
            blocked_evidence=sorted(blocked),
            unrecoverable_receipts=unavailable,
            wrong_objects=len(crossed),
            receipts=signed_count,
            isolated=True,
            differences=issues,
            unresolved=missing,
            ledger_time=log["at"],
            head_agrees=bool(log["head"] and log["head"][1] == check["head"]),
            anchored=anchored,
            old_grants_enabled=False,
            revoked_scopes=lost,
            restored_holds=len(log["holds"]),
            revocations=len(log["revoked"]),
            tables=len(s["tables"]),
        )

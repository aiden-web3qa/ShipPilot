"""Signed restrictive changes only. Never invoke against the serving generation."""

import json
import sqlite3
from base64 import b64decode, b64encode
from contextlib import closing
from datetime import datetime
from pathlib import Path

import psycopg
import rfc8785
from cryptography.exceptions import InvalidSignature
from psycopg.rows import dict_row

from core import audit
from core.common import Problem, digest, now, require, utc
from core.db import scope
from edge.seal import resolve

FORMAT = "ship-h06-restrictions-v1"
TENANT = "DEMO"
GATES = ("write_enabled", "workers_enabled", "recycle_enabled", "read_enabled", "submission_enabled")


def _audit(c, env):
    anchors = sorted(env.vault.glob("*.json"))
    latest = json.loads(anchors[-1].read_bytes()) if anchors else None
    rows = c.execute(
        "select * from audit_log where tenant_id='DEMO' and chain_id='main' order by chain_seq"
    ).fetchall()
    valid = audit.validate_chain(rows, latest, env.anchor_sign.public_key(), TENANT)
    head = c.execute(
        "select chain_seq,row_hash from chain_head where tenant_id='DEMO' and chain_id='main'"
    ).fetchone()
    require(
        (not rows and head is None)
        or (head and head["chain_seq"] == len(rows) and head["row_hash"] == valid["head"]),
        409,
        "AUDIT_HEAD",
    )
    return dict(
        head=valid["head"],
        count=len(rows),
        anchored=valid["anchored"],
        hashes=[r["row_hash"] for r in rows],
    )


def _scope_id(row):
    return digest([row[k] for k in ("tenant_id", "shop_id", "warehouse_id", "actor_id", "role_code")])


def _labels(c):
    return c.execute("""select shop_id,asset_id,source_hash,source_version,revision,state from p3_label_frame
                        where tenant_id='DEMO' and authorized and state<>'WITHDRAWN' order by shop_id,asset_id""").fetchall()


def _signed(env, body):
    return b64encode(env.anchor_sign.sign(rfc8785.dumps(body))).decode("ascii")


def _authority(env, ledger):
    require(
        isinstance(ledger, dict) and ledger.get("tenant") == TENANT and ledger.get("format") == FORMAT,
        409,
        "REPLAY_SCOPE",
    )
    fields = {k: v for k, v in ledger.items() if k != "signature_b64"}
    try:
        env.anchor_sign.public_key().verify(
            b64decode(ledger["signature_b64"], validate=True), rfc8785.dumps(fields)
        )
    except (InvalidSignature, KeyError, ValueError, TypeError) as exc:
        raise Problem(409, "REPLAY_SIGNATURE") from exc
    return fields


def _cluster(c, env):
    row = c.execute("""select current_setting('data_directory') as folder,
                     system_identifier::text as ident from pg_control_system()""").fetchone()
    require(
        row and Path(row["folder"]).resolve() == (env.root.parent / "pg/data").resolve(),
        409,
        "REPLAY_DATABASE",
    )
    return row["ident"]


def _edge(env):
    require(
        env.edge.resolve() == (env.root / "station.sqlite3").resolve() and not env.edge.is_symlink(),
        409,
        "REPLAY_EDGE",
    )
    return env.edge.resolve(strict=True).as_uri()


def capture(env):
    """Caller holds env.freeze and verifies no ongoing capture. Contains no bearer tokens or hold text."""
    require(getattr(env, "persistent", False) and not env.restored, 409, "REPLAY_SOURCE")
    with (
        psycopg.connect(env.owner, row_factory=dict_row) as c,
        closing(sqlite3.connect(_edge(env) + "?mode=ro", uri=True)) as db,
    ):
        c.execute("set transaction isolation level repeatable read,read only")
        scope(c, TENANT)
        db.execute("begin")
        ledger = dict(
            format=FORMAT, tenant=TENANT, source=_cluster(c, env), at=utc(now()), audit=_audit(c, env)
        )
        ledger["holds"] = [
            dict(
                id=r["id"],
                evidence_id=r["eid"],
                manifest=r["manifest_sha256"],
                station=r["station_id"],
                opened=r["opened_at"].isoformat(),
                review=r["review_at"].isoformat(),
                detail=digest([r["actor_id"], r["reason"]]),
            )
            for r in c.execute("""select h.hold_id::text id,h.evidence_id::text eid,e.manifest_sha256,e.station_id,
                        h.opened_at,h.review_at,h.actor_id,h.reason from hold h join evidence e using(tenant_id,evidence_id)
                        where h.tenant_id='DEMO' and h.released_at is null order by h.hold_id""")
        ]
        ledger["revocations"] = [
            dict(id=r["id"], target=digest([r["return_id"], r["snapshot_id"]]), status=r["status"])
            for r in c.execute("""select export_id::text id,return_id,snapshot_id::text,
                    case when status='REVOKED' then 'REVOKED' else 'EXPIRED' end as status from export_job
                    where tenant_id='DEMO' and (status in ('REVOKED','EXPIRED') or expires_at<=current_timestamp)
                    order by export_id""")
        ]
        ledger["corrections"] = c.execute("""select delivery_id::text id,export_id::text from delivery
                       where tenant_id='DEMO' and correction_due order by delivery_id""").fetchall()
        ledger["disabled"] = [
            r["station_id"]
            for r in c.execute(
                "select station_id from station where tenant_id='DEMO' and not enabled order by station_id"
            )
        ]
        ledger["gates"] = {
            r["shop_id"]: [k for k in GATES if not r[k]]
            for r in c.execute("select * from service_gate where tenant_id='DEMO' order by shop_id")
        }
        ledger["rights"] = {
            _scope_id(r): r["expires_at"].isoformat()
            for r in c.execute("""select * from role_scope where tenant_id='DEMO'
                       and revoked_at is null and expires_at>current_timestamp""")
        }
        ledger["withdrawals"] = [
            dict(
                shop_id=r["shop_id"],
                batch_id=r["batch_id"],
                sample_id=r["sample_id"],
                at=r["withdrawn_at"].isoformat(),
            )
            for r in c.execute(
                "select * from p2_sample_withdrawal where tenant_id='DEMO' order by shop_id,batch_id,sample_id"
            )
        ]
        ledger["labels"] = [digest(r) for r in _labels(c)]
        ledger["graphs"] = [digest(r) for r in _graphs(c)]
        ledger["removed"] = [
            dict(evidence_id=eid, id=aid, batch=batch, bytes=n, sha256=sha, station=site)
            for eid, aid, batch, n, sha, site in db.execute("""select r.evidence_id,r.asset_id,r.batch,r.bytes,a.sha256,s.station
              from released_copy r left join local_asset a using(tenant,evidence_id,asset_id)
              left join local_session s using(tenant,evidence_id)
              where r.tenant='DEMO' order by r.evidence_id,r.asset_id""")
        ]
    return dict(ledger, signature_b64=_signed(env, ledger))


def _graphs(c):
    return c.execute("""select shop_id,dataset,generation,key_id from p2_rel_scope
                      where tenant_id='DEMO' order by shop_id,dataset""").fetchall()


def _issue(issues, kind, item, issue):
    issues.append(
        dict(
            kind=kind,
            id=item["id"],
            issue=issue,
            evidence_id=item.get("evidence_id", ""),
            station=item.get("station") or "",
        )
    )


def _isolate(c, ledger):
    # Isolated state only. Restored sessions never keep read, submit or release capability.
    c.execute("""update service_gate set write_enabled=false,read_enabled=false,recycle_enabled=false,
              workers_enabled=false,submission_enabled=false,revision=revision+1,reason='RECOVERY_ISOLATION'
              where tenant_id='DEMO' and (write_enabled or read_enabled or workers_enabled or
                      recycle_enabled or submission_enabled)""")
    c.execute(
        "update station set enabled=false where tenant_id='DEMO' and enabled and station_id=any(%s)",
        (ledger["disabled"],),
    )
    c.execute(
        "update access_grant set revoked_at=current_timestamp where tenant_id='DEMO' and revoked_at is null"
    )
    c.execute(
        "update read_lease set closed_at=current_timestamp where tenant_id='DEMO' and closed_at is null"
    )
    c.execute(
        "update export_approval set revoked_at=current_timestamp where tenant_id='DEMO' and revoked_at is null"
    )
    c.execute(
        "update shift_ticket set revoked_at=current_timestamp where tenant_id='DEMO' and revoked_at is null"
    )
    c.execute(
        "update release_permit set state='REVOKED' where tenant_id='DEMO' and state in ('ISSUED','CONFIRMED')"
    )
    for row in c.execute(
        "select * from role_scope where tenant_id='DEMO' and revoked_at is null"
    ).fetchall():
        valid = ledger["rights"].get(_scope_id(row))
        c.execute(
            """update role_scope set revoked_at=case when %s::timestamptz is null then current_timestamp end,
                    expires_at=least(expires_at,%s::timestamptz)
                    where tenant_id='DEMO' and (actor_id,shop_id,warehouse_id,role_code)=(%s,%s,%s,%s)
                    and (%s::timestamptz is null or expires_at>%s::timestamptz)""",
            (
                valid,
                valid,
                row["actor_id"],
                row["shop_id"],
                row["warehouse_id"],
                row["role_code"],
                valid,
                valid,
            ),
        )


def _hold(c, db, item, issues):
    eid, hid = item["evidence_id"], item["id"]
    target = c.execute(
        """select manifest_sha256,station_id from evidence where tenant_id='DEMO' and evidence_id=%s for update""",
        (eid,),
    ).fetchone()
    if not target or (target["manifest_sha256"], target["station_id"]) != (
        item["manifest"],
        item["station"],
    ):
        _issue(issues, "holds", item, "MISSING" if not target else "CHANGED")
        return False
    current = c.execute(
        """select evidence_id::text,released_at,opened_at,review_at,actor_id,reason from hold
             where tenant_id='DEMO' and hold_id=%s""",
        (hid,),
    ).fetchone()
    if current:
        fingerprint = (
            current["reason"]
            if current["actor_id"] == "replay:system"
            else digest([current["actor_id"], current["reason"]])
        )
        if (
            current["evidence_id"] != eid
            or current["released_at"]
            or current["opened_at"] != datetime.fromisoformat(item["opened"])
            or current["review_at"] != datetime.fromisoformat(item["review"])
            or fingerprint != item["detail"]
        ):
            _issue(issues, "holds", item, "CONFLICT")
            return False
    else:
        c.execute(
            """insert into hold(tenant_id,hold_id,evidence_id,reason,actor_id,opened_at,review_at)
            values('DEMO',%s,%s,%s,'replay:system',%s,%s)""",
            (hid, eid, item["detail"], item["opened"], item["review"]),
        )
        c.execute("update evidence set version=version+1 where tenant_id='DEMO' and evidence_id=%s", (eid,))
    local = db.execute(
        "select manifest_sha256 from transfer where tenant='DEMO' and evidence_id=?", (eid,)
    ).fetchone()
    if local and local[0] != item["manifest"]:
        _issue(issues, "edge", item, "CHANGED")
        return False
    db.execute("update transfer set frozen=1 where tenant='DEMO' and evidence_id=? and frozen=0", (eid,))
    return True


def _revocations(c, ledger, issues):
    n = 0
    for item in ledger["revocations"]:
        row = c.execute(
            """select status,return_id,snapshot_id::text from export_job where tenant_id='DEMO' and export_id=%s for update""",
            (item["id"],),
        ).fetchone()
        if not row or digest([row["return_id"], row["snapshot_id"]]) != item["target"]:
            _issue(issues, "exports", item, "MISSING" if not row else "CHANGED")
            continue
        if row["status"] not in ("REVOKED", "EXPIRED"):
            c.execute(
                "update export_job set status=%s,version=version+1 where tenant_id='DEMO' and export_id=%s",
                (item["status"], item["id"]),
            )
        n += 1
    for note in ledger["corrections"]:
        row = c.execute(
            """update delivery set correction_due=true where tenant_id='DEMO' and delivery_id=%s and export_id=%s returning delivery_id""",
            (note["id"], note["export_id"]),
        ).fetchone()
        if not row:
            _issue(issues, "deliveries", note, "MISSING")
    return n


def _derived(c, ledger, issues):
    for item in ledger["withdrawals"]:
        ref = (item["shop_id"], item["batch_id"], item["sample_id"])
        c.execute(
            """insert into p2_sample_withdrawal values('DEMO',%s,%s,%s,%s) on conflict do nothing""",
            (*ref, item["at"]),
        )
        c.execute(
            """update p2_vector set authorized=false where tenant_id='DEMO' and kind='batch' and authorized
           and (shop_id,batch_id,sample_id)=(%s,%s,%s)""",
            ref,
        )
        c.execute(
            """update p2_comparison set invalidated_at=%s where tenant_id='DEMO' and invalidated_at is null
              and shop_id=%s and batch_id=%s and %s=any(uses_samples)""",
            (item["at"], *ref),
        )
    c.execute(
        """update p3_label_policy set enabled=false,revision=revision+1 where tenant_id='DEMO' and enabled"""
    )
    allowed = set(ledger["labels"])
    for frame in _labels(c):
        if digest(frame) not in allowed:
            c.execute(
                """update p3_label_frame set authorized=false,state='WITHDRAWN',revision=revision+1
                       where tenant_id='DEMO' and shop_id=%s and asset_id=%s""",
                (frame["shop_id"], frame["asset_id"]),
            )
    graphs = set(ledger["graphs"])
    for graph in _graphs(c):
        if digest(graph) not in graphs:
            _issue(issues, "graphs", dict(id=digest(graph)), "OUTDATED_SCOPE")


def _removed(env, db, ledger, issues):
    for item in ledger["removed"]:
        row = db.execute(
            """select r.batch,r.bytes,i.state,a.sha256,a.rel_path,s.station
              from local_asset a left join released_copy r using(tenant,evidence_id,asset_id)
              left join cleanup_intent i using(tenant,evidence_id,batch)
              left join local_session s using(tenant,evidence_id)
              where a.tenant='DEMO' and a.evidence_id=? and a.asset_id=?""",
            (item["evidence_id"], item["id"]),
        ).fetchone()
        if not row:
            _issue(issues, "assets", item, "MISSING_DISPOSITION")
        elif resolve(env.root, row[4]).exists():
            _issue(issues, "assets", item, "REMOVED_COPY_PRESENT")
        elif (
            row[:4] != (item["batch"], item["bytes"], "FINISHED", item["sha256"])
            or row[5] != item["station"]
        ):
            _issue(issues, "assets", item, "DISPOSITION_CONFLICT")


def replay(env, ledger):
    """Apply protective state to an offline trial, never authorize its promotion."""
    require(
        getattr(env, "restored", False) is True
        and getattr(env, "persistent", False)
        and not hasattr(env, "accounts")
        and not hasattr(env, "repo")
        and env.app.state.db.pool.closed,
        409,
        "NOT_ISOLATED",
    )
    data = _authority(env, ledger)
    issues: list[dict] = []
    # The trial has no clients or workers. Errors discard the whole trial, not the source.
    with psycopg.connect(env.owner, row_factory=dict_row) as c:
        scope(c, TENANT)
        require(_cluster(c, env) != data["source"], 409, "REPLAY_SOURCE")
        lineage = _audit(c, env)
        require(lineage["hashes"] == data["audit"]["hashes"][: lineage["count"]], 409, "REPLAY_LINEAGE")
        require(
            c.execute("""select 1 from pg_stat_activity where datname=current_database() and
                pid<>pg_backend_pid() and backend_type='client backend'""").fetchone()
            is None,
            409,
            "NOT_ISOLATED",
        )
        with closing(sqlite3.connect(_edge(env) + "?mode=rw", uri=True)) as db, db:
            db.execute("pragma foreign_keys=on")
            db.execute("begin immediate")
            _isolate(c, data)
            holds = sum(_hold(c, db, item, issues) for item in data["holds"])
            revoked = _revocations(c, data, issues)
            _derived(c, data, issues)
            _removed(env, db, data, issues)
            other = c.execute("""select (select count(*) from role_scope where tenant_id='DEMO' and revoked_at is not null)
                +(select count(*) from station where tenant_id='DEMO' and not enabled)
                +(select count(*) from delivery where tenant_id='DEMO' and correction_due)
                +(select count(*) from p2_sample_withdrawal where tenant_id='DEMO')
                +(select count(*) from p3_label_frame where tenant_id='DEMO' and not authorized)
                +(select count(*) from export_approval where tenant_id='DEMO' and revoked_at is not null)
                +(select count(*) from access_grant where tenant_id='DEMO' and revoked_at is not null) as n""").fetchone()
    env.pilot_paused = True
    return dict(
        holds=holds,
        revocations=revoked,
        restricted=other["n"] if other else 0,
        unresolved=issues,
        removed=len(data["removed"]),
        isolated=True,
        source_audit=data["audit"]["count"],
    )

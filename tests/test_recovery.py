"""Regression cases from the developer walkthrough."""

import hashlib
import json
import sqlite3
from uuid import uuid4

import psycopg
import pytest

from core.uow import Context
from edge.db import connect, migrate
from tests.test_permissions import shift
from tests.test_service import order, push


def test_D03_inventory_backup_and_dry_run(tmp_path):
    f = tmp_path / "v11.db"
    migrate(f, 11)
    raw = tmp_path / "frame"
    raw.write_bytes(b"camera")
    digest = hashlib.sha256(raw.read_bytes()).hexdigest()
    with connect(f) as c:
        c.execute("insert into local_session values ('T','S','ST','E','TK','B',1,1,'SEALED')")
        c.execute("insert into local_asset values('T','E','file',1,'frame',6,?,'HASHED')", (digest,))
        c.execute(
            "insert into transfer(tenant,evidence_id,manifest_sha256,state) values('T','E',?,'HASHED')",
            (digest,),
        )
    raw.write_bytes(b"broken")
    with pytest.raises(RuntimeError, match="asset mismatch"):
        migrate(f)
    with connect(f) as c:
        assert c.execute("pragma user_version").fetchone() == (11,)
    raw.write_bytes(b"camera")
    save = migrate(f)
    report = json.loads(save.with_suffix(".json").read_text("utf8"))
    assert report["backlog"] == 1 and report["files"][0]["sha256"] == digest
    with connect(save) as c:
        assert c.execute("pragma user_version").fetchone() == (11,)
    with connect(f) as c:
        assert c.execute("select count(*) from transfer").fetchone() == (1,)


def test_D03_failed_preview_does_not_touch_source(tmp_path):
    f = tmp_path / "v11.db"
    migrate(f, 11)
    with connect(f) as c:
        c.execute("create table station_state(incompatible text)")
    with pytest.raises(sqlite3.Error):
        migrate(f)
    with connect(f) as c:
        assert c.execute("pragma user_version").fetchone() == (11,)
    assert list(tmp_path.glob("*.bak"))


def test_D04_recheck_follows_role_revocation(env, http):
    packet = shift(env, http)
    tid = packet["body"]["shift_ticket_id"]
    with psycopg.connect(env.owner, autocommit=True) as c:
        c.execute("update ship_p1.role_scope set revoked_at=clock_timestamp() where actor_id='picker'")
        try:
            reply = http.get("/v1/shifts/" + tid, headers=env.headers("picker", None, "ST-03"))
            assert reply.json()["status"] == "REVOKED"
            ctx = Context("DEMO", "picker", str(uuid4()), "ST-03")
            assert env.local.offline(ctx, "ST-03")["state"] == "UNREADY"
        finally:
            c.execute("update ship_p1.role_scope set revoked_at=null where actor_id='picker'")


def test_D04_handover_evidence_and_automatic_freeze(env, http):
    packet = shift(env, http)
    tid = packet["body"]["shift_ticket_id"]
    gate = env.local.gates["DEMO", "ST-03"]
    with connect(env.edge) as c:
        c.execute(
            "insert into local_session values ('DEMO','after','ST-03','film',?,?,1,1,'RECORDING')",
            (tid, env.boot),
        )
        env.local.handover(c, "DEMO", "after", "receiver", gate.zero + 1000)
        c.execute("update local_session set state='SEALED' where session_id='after'")
        c.execute(
            "insert into transfer(tenant,evidence_id,manifest_sha256,state) values('DEMO','film',?,'HASHED')",
            ("e" * 64,),
        )
        ev = json.loads(
            c.execute(
                "select body_json from event_log where kind='HANDOVER' and session_id='after'"
            ).fetchone()[0]
        )
        assert ev == {"original_actor": "picker", "relief_actor": "receiver", "ticket": tid}
    with psycopg.connect(env.owner) as c:
        c.execute("update ship_p1.shift_ticket set revoked_at=not_before where ticket_id=%s", (tid,))
    assert (
        http.get("/v1/shifts/" + tid, headers=env.headers("picker", None, "ST-03")).json()["status"]
        == "REVOKED"
    )
    with connect(env.edge) as c:
        assert c.execute("select state from local_session where session_id='after'").fetchone() == (
            "QUARANTINED",
        )
        assert c.execute("select frozen from transfer where evidence_id='film'").fetchone() == (1,)


def test_D05_private_anchor_detects_damaged_chain_head(env, http):
    from worker.anchor import anchor_once

    push(http, env, order("badHead"))
    with psycopg.connect(env.owner, autocommit=True) as c:
        c.execute("update ship_p1.chain_head set row_hash=repeat('1',64) where tenant_id='DEMO'")
        try:
            with pytest.raises(ValueError, match="chain head"):
                anchor_once(env.dsns["anchor"], "DEMO", env.vault, env.anchor_sign)
        finally:
            c.execute("""update ship_p1.chain_head h set row_hash=l.row_hash from ship_p1.audit_log l where
             h.tenant_id='DEMO' and l.tenant_id=h.tenant_id and l.chain_seq=h.chain_seq""")


def test_D05_lost_external_anchor_fails_and_recovers(env, http):
    from worker.anchor import anchor_once, run_pending

    push(http, env, order("lostAnchor"))
    anchor_once(env.dsns["anchor"], "DEMO", env.vault, env.anchor_sign)
    latest = sorted(env.vault.glob("*.json"))[-1]
    saved = latest.with_suffix(".missing")
    latest.rename(saved)
    try:
        with pytest.raises(ValueError, match="missing external"):
            run_pending(env.dsns, "DEMO", env.vault, env.anchor_sign)
    finally:
        saved.rename(latest)
    with psycopg.connect(env.owner) as c:
        assert c.execute("""update ship_p1.job set available_at=clock_timestamp() where state='WAIT' and
             tenant_id='DEMO' and last_error='ANCHOR_FAILED' returning job_id""").fetchone()
    assert run_pending(env.dsns, "DEMO", env.vault, env.anchor_sign)["body"]["count"] > 0


def test_D06_order_adapter_scope_and_code(env, http):
    from adapters.order_source import internal_id

    aa = internal_id("DEMO", "DEMO", "SHOP-A", "0001")
    assert aa == internal_id("DEMO", "DEMO", "SHOP-A", "0001")
    assert aa != internal_id("DEMO", "DEMO", "SHOP-B", "0001")
    assert aa != internal_id("DEMO", "DEMO", "SHOP-A", "1")
    data = order("nul")
    data["packages"][0]["lines"][0]["sku_id"] = "a" + chr(0)
    assert push(http, env, data).status_code == 422

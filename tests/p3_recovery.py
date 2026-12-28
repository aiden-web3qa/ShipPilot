"""End-to-end T18 lab restores. Every source, fault and target is local and disposable."""

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter

import httpx
import psycopg
import pytest

from core.common import Problem, now, utc
from lab.cluster import temporary
from lab.replay import read
from lab.runtime import laboratory
from lab.server import serve
from ops.reconcile import backup, ledger, restore, signed
from phase2 import relations, vision
from phase3 import recovery, shadow, timeproof
from tests import p2_runtime, p3_labels, p3_timeproof
from tests.test_delivery30 import complete, download, export, pull
from tests.test_service import key
from tests.test_workflow24 import case, post, shipment
from worker.anchor import anchor_once


def save(name, data):
    if folder := os.getenv("P3_REPORT"):
        target = Path(folder)
        target.mkdir(exist_ok=True, parents=True)
        (target / (name + ".json")).write_text(
            json.dumps(data, ensure_ascii=False, indent=2, default=str), "utf8"
        )


def setup_assist(line, rid):
    env, h = line
    task = p2_runtime.submit(line, rid, kind="COMPARE", demo="product")
    env.assist.process(task["task_id"])
    assert p2_runtime.call(line, rid)["COMPARE"]["status"] == "READY"
    assert p2_runtime.submit(line, rid)["status"] == "PENDING"
    assert p2_runtime.call(line, rid, "/graph")["nodes"]
    if env.third:
        resp = h.post(
            "/v3/migration",
            headers=env.headers("lead", key()),
            json=dict(action="CANARY", rid=rid, revision=0),
        )
        assert resp.is_success and resp.json()["graph"]["selected"] == "projection", resp.text
        assert shadow.capture(env) >= 1


def restrict(line, rid, eid, j):
    env, h = line
    held = post(
        line,
        "evidence/" + eid + "/holds",
        dict(
            expected_version=2,
            action="HOLD",
            reason="恢复演练保全",
            review_at=utc(now() + timedelta(days=1)),
            hold_id=None,
        ),
        "both",
    )
    assert held["frozen"]
    post(
        line,
        "exports/" + j["export_id"] + "/revocations",
        dict(export_version=j["version"], reason="模拟撤销授权"),
        "lead",
    )
    with psycopg.connect(env.owner) as c:
        assert c.execute("update ship_p1.role_scope set revoked_at=now() where actor_id='appeal'").rowcount
        c.execute("select nextval('ship_p1.p3_shadow_event_seq_seq')")
    p2_runtime.call(line, rid, "/withdraw", dict(sample_id="B2", reason="来源授权终止"))
    with env.app.state.db.transaction("DEMO") as c:
        relations.withdraw(c, "DEMO", "SHOP-A", rid, "phone")
    frame = p3_labels.call(line, "A03")
    p3_labels.call(
        line, "A03/withdraw", dict(revision=frame["revision"], reason="模拟撤回图像授权"), who="lead"
    )
    assert p3_labels.call(line, "A03", expected=403)


def inspect(c, result):
    c.execute("set local search_path=ship_p1,pg_catalog")
    for query in [
        "service_gate where read_enabled or write_enabled or workers_enabled or recycle_enabled or submission_enabled",
        "role_scope where actor_id='appeal' and revoked_at is null",
        "access_grant where revoked_at is null",
        "shift_ticket where revoked_at is null",
        "release_permit where state in ('ISSUED','CONFIRMED')",
        "p2_delivery",
        "p2_task where status='PENDING'",
        "p2_vector where kind='batch' and sample_id='B2'",
        "p2_rel_alias",
        "p2_rel_node",
        "p3_projection",
        "p3_cursor where enabled",
        "p3_label_frame where asset_id='A03' and authorized",
        "p3_label_policy where enabled",
        "p3_shadow_gate where mode='SHADOW'",
        "p3_timeproof where state='QUEUED' or lease is not null",
    ]:
        assert not c.execute("select 1 from " + query).fetchone(), query
    for query in [
        "hold join evidence using (tenant_id,evidence_id) where released_at is null and evidence.version=3",
        "export_job where status='REVOKED'",
        "p2_task where status='MANUAL' and reason='RECOVERY_ISOLATION'",
        "p2_sample_withdrawal where sample_id='B2'",
        "p3_shadow_pair",
        "p3_shadow_gate where mode='RULE'",
        "p3_label_frame where asset_id='A03' and state='WITHDRAWN'",
        "p3_timeproof where state='TSA_PENDING'",
        "evaluation join return_case on return_case.latest_eval_id=evaluation.eval_id",
    ]:
        assert c.execute("select 1 from " + query).fetchone(), query
    t, r, res = c.execute("select tenant_id,return_id,result from p2_task where kind='COMPARE'").fetchone()
    from psycopg.rows import dict_row

    with c.cursor(row_factory=dict_row) as cur:
        visible = vision.visible(cur, t, "SHOP-A", r, res)
    assert visible["withdrawn"] and not any(i["kind"] == "batch" for i in visible["images"])
    for table, col in (("p3_shadow_event", "seq"), ("audit_log", "log_id")):
        maximum = c.execute(f"select max({col}) from {table}").fetchone()[0]
        allocated = c.execute("select nextval(pg_get_serial_sequence(%s,%s))", (table, col)).fetchone()[0]
        assert allocated == int(result["next_ids"][table + "." + col]) > maximum
    assert c.execute("select 1 from p2_vector").fetchone()
    generated = c.execute(
        """select attname from pg_attribute where attrelid='p2_vector'::regclass and attgenerated<>''"""
    ).fetchall()
    if generated:
        assert not c.execute("select 1 from p2_vector where projected is null").fetchone()
    return [row[0] for row in generated]


def test_T18_03_05_isolated_restore(tmp_path):
    snap, book = tmp_path / "backup", tmp_path / "independent"
    with (
        temporary() as pg,
        laboratory(pg, tmp_path / "source", phase3=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, timeout=30, trust_env=False) as h,
    ):
        line = env, h
        post(line, "orders/events", read("02")["exchanges"][0]["body"], "adapter")
        _, req, _ = complete(line)
        eid = req["evidence_ids"][0]
        job = export(line, req)
        grant = download(line, job)
        assert pull(line, grant).is_success
        p3_timeproof.call(line, "submit", eid)
        assert timeproof.run_once(env)
        assert p3_timeproof.call(line, eid=eid)["proof"]["verified"]
        p3_timeproof.call(line, "submit")
        rid = case(line, "reconcile")[0]["return_id"]
        setup_assist(line, rid)
        assert p3_labels.call(line, "samples", {}, who="lead")["count"] == 12
        anchor_once(env.dsns["anchor"], "DEMO", env.vault, env.anchor_sign)
        pk = env.anchor_sign.public_key()
        at = backup(env, snap)
        initial = signed(snap, pk)
        assert "projected" not in initial["columns"]["p2_vector"]
        with pytest.raises(Problem, match="NO_INDEPENDENT_RECORD"):
            restore(snap, book, pk, None, tmp_path / "denied")
        restrict(line, rid, eid, job)
        assert pull(line, grant).status_code == 404
        anchor_once(env.dsns["anchor"], "DEMO", env.vault, env.anchor_sign)
        ledger(env, book)
        journal = signed(book, pk)
        assert int(journal["next"]["p3_shadow_event.seq"]) > int(initial["next"]["p3_shadow_event.seq"])
    outage = now()
    start = perf_counter()
    with temporary() as target:
        result = restore(snap, book, pk, target, tmp_path / "restored")
        assert result["isolated"] and result["head_agrees"]
        assert result["anchored"] == journal["head"][0] > 0
        assert (
            not result["differences"] and not result["unresolved"] and not result["unrecoverable_receipts"]
        )
        assert result["checked"] == 7
        assert result["receipts"] == result["timeproofs"] == result["packages"] == 1
        assert result["next_ids"]["p3_shadow_event.seq"] == journal["next"]["p3_shadow_event.seq"]
        assert all(
            result["stopped"][k] >= 1
            for k in (
                "restricted_frames",
                "manual_tasks",
                "invalidated",
                "withdrawn_vectors",
                "revoked_graphs",
                "stopped_shadow",
                "stopped_projections",
                "stopped_tsa",
            )
        )
        with psycopg.connect(target) as c:
            generated = inspect(c, result)
        ready = now()
        elapsed = perf_counter() - start
        result.update(
            scenario="T18-03 / T18-05",
            simulation=True,
            phase=[1, 2, 3],
            generated=generated,
            recovery_point=at,
            outage=utc(outage),
            isolated_ready=utc(ready),
            rpo_seconds=round((outage - datetime.fromisoformat(at)).total_seconds(), 3),
            isolated_recovery_seconds=round(elapsed, 3),
            business_rto_seconds=None,
            reopened=False,
            approved_targets=None,
            limitation="仅计至隔离库对账完成。未获业务复工授权，未测复工后的完整接单时长。",
        )
        save("recovery", result)
        with pytest.raises(RuntimeError, match="already present"):
            restore(snap, book, pk, target, tmp_path / "reuse")


def test_T18_04_swapped_references(tmp_path):
    snap, book = tmp_path / "backup", tmp_path / "independent"
    with (
        temporary() as pg,
        laboratory(pg, tmp_path / "source", phase3=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, timeout=30, trust_env=False) as h,
    ):
        line = env, h
        post(line, "orders/events", read("02")["exchanges"][0]["body"], "adapter")
        _, req, a = complete(line)
        export(line, req)
        first = req["evidence_ids"][0]
        second, _, b = shipment(line)
        assert first != second and len(a) == len(b)
        # Both references and versions are swapped before a genuine signed backup.
        # The actual object files and signed receipt payloads are left untouched.
        with psycopg.connect(pg) as c:
            for origin, other in [(a[0], b[0]), (b[0], a[0])]:
                assert (
                    c.execute(
                        "update ship_p1.asset set object_ref=%s,version_id=%s where asset_id=%s",
                        (other["object_ref"], other["version_id"], origin["asset_id"]),
                    ).rowcount
                    == 1
                )
        anchor_once(env.dsns["anchor"], "DEMO", env.vault, env.anchor_sign)
        pk = env.anchor_sign.public_key()
        backup(env, snap)
        ledger(env, book)
    with temporary() as target:
        result = restore(snap, book, pk, target, tmp_path / "restored")
        assert result["checked"] == len(a) + len(b)
        assert result["wrong_objects"] == result["receipts"] == 2
        assert set(result["blocked_evidence"]) == {first, second}
        assert len(result["unrecoverable_receipts"]) == 2
        assert {x["asset_id"] for x in result["differences"] if x["reason"] == "WRONG_OBJECT"} == {
            a[0]["asset_id"],
            b[0]["asset_id"],
        }
        with psycopg.connect(target) as c:
            assert c.execute("select status from ship_p1.export_job").fetchone() == ("REVOKED",)
            assert not c.execute(
                "select 1 from ship_p1.service_gate where read_enabled or submission_enabled"
            ).fetchone()
        save("recovery-swapped", result)


def test_T18_03_phase2_only(tmp_path):
    snap, book = tmp_path / "backup", tmp_path / "independent"
    with (
        temporary() as pg,
        laboratory(pg, tmp_path / "source", phase2=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, timeout=30, trust_env=False) as h,
    ):
        line = env, h
        rid = case(line, "fallback-restore")[0]["return_id"]
        assert p2_runtime.submit(line, rid)["status"] == "PENDING"
        anchor_once(env.dsns["anchor"], "DEMO", env.vault, env.anchor_sign)
        pk = env.anchor_sign.public_key()
        backup(env, snap)
        ledger(env, book)
    with temporary() as target:
        result = restore(snap, book, pk, target, tmp_path / "restored")
        assert result["stopped"]["manual_tasks"] == 1 and result["head_agrees"]
        with psycopg.connect(target) as c:
            assert c.execute("select to_regclass('ship_p1.p3_shadow_gate')").fetchone() == (None,)
            assert c.execute("select status from ship_p1.p2_task").fetchone() == ("MANUAL",)
            # Exercise stored generated columns even when the optional pgvector extension is absent.
            c.execute("""create temp table computed_sample(n integer,
                      projected integer generated always as (n*2) stored) on commit drop""")
            c.execute("insert into computed_sample(n) values(21)")
            assert recovery.columns(c, "computed_sample") == ["n"]
            with c.cursor().copy("copy (select n from computed_sample) to stdout (format binary)") as cp:
                data = b"".join(cp)
            c.execute("delete from computed_sample")
            with c.cursor().copy("copy computed_sample(n) from stdin (format binary)") as cp:
                cp.write(data)
            assert c.execute("select * from computed_sample").fetchone() == (21, 42)

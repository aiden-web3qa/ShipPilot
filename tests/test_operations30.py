from datetime import timedelta
from time import perf_counter

import psycopg
import pytest

from core.common import Problem, now, utc
from lab.cluster import temporary
from tests.test_delivery30 import complete, download, export, pull
from tests.test_service import key, order, push
from tests.test_workflow24 import post, shipment
from tests.test_workflow24 import warehouse as warehouse
from tests.traces30 import save


def test_D28_mismatch_same_size(tmp_path):
    from ops.reconcile import compare
    from worker.bundle import sha

    a, b = tmp_path / "a", tmp_path / "b"
    a.write_bytes(b"one")
    b.write_bytes(b"two")
    idx = [
        dict(evidence_id="One", asset_id="A", size=3, sha256=sha(b"one"), file="b"),
        dict(evidence_id="Two", asset_id="B", size=3, sha256=sha(b"two"), file="a"),
    ]
    report = compare(tmp_path, idx)
    assert [x["asset_id"] for x in report] == ["A", "B"]
    save("object-differences.json", report)


def test_D28_restore_earlier(warehouse, tmp_path):
    from ops.reconcile import backup, ledger, restore
    from worker.anchor import anchor_once

    env, h = warehouse
    case, req, assets = complete(warehouse)
    j = export(warehouse, req)
    g = download(warehouse, j)
    assert pull(warehouse, g).is_success
    anchor_once(env.dsns["anchor"], "DEMO", env.vault, env.anchor_sign)
    snap = tmp_path / "backup"
    book = tmp_path / "independent"
    at = backup(env, snap)
    hid = post(
        warehouse,
        "evidence/" + req["evidence_ids"][0] + "/holds",
        dict(
            expected_version=2,
            action="HOLD",
            reason="保护",
            review_at=utc(now() + timedelta(days=1)),
            hold_id=None,
        ),
        "both",
    )
    post(
        warehouse,
        "exports/" + j["export_id"] + "/revocations",
        dict(export_version=j["version"], reason="撤销已签发授权"),
        "lead",
    )
    pk = env.anchor_sign.public_key()
    with pytest.raises(Problem):
        restore(snap, book, pk, None, tmp_path / "denied")
    with psycopg.connect(env.owner) as c:
        c.execute("update ship_p1.role_scope set revoked_at=now() where actor_id='appeal'")
    ledger(env, book)
    start = perf_counter()
    failure = utc(now())
    with temporary() as target:
        result = restore(snap, book, pk, target, tmp_path / "restored")
        assert (
            result["head_agrees"]
            and result["anchored"] > 0
            and not result["differences"]
            and result["isolated"]
            and result["checked"] == 7
        )
        with psycopg.connect(target) as c:
            assert not c.execute(
                "select 1 from ship_p1.role_scope where actor_id='appeal' and revoked_at is null"
            ).fetchone()
            for query in [
                "select count(*) from ship_p1.hold where released_at is null",
                "select count(*) from ship_p1.export_job where status='REVOKED'",
                "select count(*) from ship_p1.access_grant where revoked_at is not null",
            ]:
                assert c.execute(query).fetchone()[0] >= 1
            assert not c.execute(
                "select 1 from ship_p1.service_gate where read_enabled or workers_enabled or submission_enabled"
            ).fetchone()
        result.update(
            backup_at=at,
            failure=failure,
            isolated_ready=utc(now()),
            duration=round(perf_counter() - start, 3),
        )
        save("recovery.json", result)
    assert pull(warehouse, g).status_code == 404
    assert hid["frozen"]


def test_D30_shop_pause(warehouse):
    from ops.gates import switch
    from worker.claim import Queue

    env, h = warehouse
    q = Queue(env.dsns["worker"], "DEMO")
    from psycopg.types.json import Jsonb

    with psycopg.connect(env.owner) as c:
        c.execute(
            "insert into ship_p1.job(tenant_id,job_id,kind,business_key,input_ref,state) values('DEMO',%s,'PILOT','flight',%s,'WAIT')",
            (key(), Jsonb(dict(shop="SHOP-A"))),
        )
    assert switch(env.owner, "DEMO", "SHOP-A", 1, False, "模拟停用") == 2
    with pytest.raises(Problem):
        switch(env.owner, "DEMO", "SHOP-A", 1, True, "过期请求")
    assert not q.claim("PILOT", "test", 60)
    a = order("paused")
    assert push(h, env, a).status_code == 503
    assert push(h, env, order("accepted", "SHOP-B"), "adapterB").is_success
    assert switch(env.owner, "DEMO", "SHOP-A", 2, True, "检查通过，恢复演示") == 3
    lease = q.claim("PILOT", "new", 60)
    assert lease and q.finish(lease) and not q.finish(lease)
    assert push(h, env, a).is_success
    status = h.get("/lab/ops", headers={"X-Lab-Key": env.session})
    assert status.is_success and not any(s["submission_enabled"] for s in status.json()["gates"])
    save("monitor.json", status.json())


def test_D30_rollback_compatibility(tmp_path):
    import httpx
    from psycopg.types.json import Jsonb

    from lab.replay import read
    from lab.runtime import laboratory
    from lab.server import serve
    from ops.gates import switch
    from ops.rollback import compare
    from worker.claim import Queue

    with (
        temporary() as owner,
        laboratory(owner, tmp_path / "day30") as env,
        serve(env.app) as addr,
        httpx.Client(base_url=addr, timeout=25, trust_env=False) as h,
    ):
        line = env, h
        post(line, "orders/events", read("02")["exchanges"][0]["body"], "adapter")
        case, req, assets = complete(line)
        j = export(line, req)
        g = download(line, j)
        extra, _, _ = shipment(line)
        post(
            line,
            "evidence/" + extra + "/holds",
            dict(
                expected_version=2,
                action="HOLD",
                reason="保留",
                review_at=utc(now() + timedelta(days=1)),
                hold_id=None,
            ),
            "both",
        )
        post(
            line,
            "exports/" + j["export_id"] + "/revocations",
            dict(export_version=j["version"], reason="切换版本"),
            "lead",
        )
        q = Queue(env.dsns["worker"], "DEMO")
        with psycopg.connect(owner) as c:
            c.execute(
                "insert into ship_p1.job(tenant_id,job_id,kind,business_key,input_ref,state) values('DEMO',%s,'TRANSIT','keep',%s,'WAIT')",
                (key(), Jsonb(dict(shop="SHOP-A"))),
            )
        for shop in ("SHOP-A", "SHOP-B"):
            switch(owner, "DEMO", shop, 1, False, "回退隔离演练")
        report = compare(env.dsns["api"], "DEMO", "lead", [req["evidence_ids"][0], extra], "R-01")
        assert (
            report["same"]
            and report["holds"] == 1
            and report["active_grants"] == 0
            and all(r["receipt"] for r in report["evidence"])
        )
        assert not q.claim("TRANSIT", "pause", 60)
        assert pull(line, g).status_code == 404
        switch(owner, "DEMO", "SHOP-A", 2, True, "复核后恢复模拟写入")
        lease = q.claim("TRANSIT", "handover", 60)
        assert lease and q.finish(lease) and not q.finish(lease)
        save("rollback.json", report)


def test_D29_disk_observer(warehouse, tmp_path):
    from ops.watch import observe

    env, _ = warehouse
    out = tmp_path / "watch.csv"
    result = observe(env.edge, out, True)
    assert result["elapsed_s"] < 86400 and not result["continuous_24h"]
    assert result["samples"] == 1 and result["min_free"] > 0
    with pytest.raises(FileExistsError):
        observe(env.edge, out, True)
    save("observer.json", result)

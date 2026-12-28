"""One real sealed demo shipment and a private graph projection."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from core.common import Problem
from edge.db import connect
from lab.cluster import temporary
from lab.runtime import laboratory
from lab.server import serve
from phase2 import relations
from phase3.migration import Update
from tests.test_pipeline import make_session, seed, submit
from tests.test_workflow24 import case


def save(name, value):
    if folder := os.getenv("P3_REPORT"):
        (Path(folder) / (name + ".json")).write_text(
            json.dumps(value, ensure_ascii=False, indent=2, default=str), "utf8"
        )


@pytest.fixture(scope="module")
def warehouse3(tmp_path_factory):
    with (
        temporary() as pg,
        laboratory(pg, tmp_path_factory.mktemp("upgrade"), phase3=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=40) as h,
    ):
        seed(env, h)
        yield env, h


def test_T17_02_preflight_and_recovery(warehouse3):
    env, h = warehouse3
    u = env.upgrade
    evidence = make_session(env, h)
    assert u.status()["backlog"] == 1
    with connect(env.edge) as c:
        c.execute(
            "insert into local_session(tenant,session_id,station,evidence_id,ticket,boot_id,controller_epoch,state) values('DEMO','pending','RC-02','active','shift','sim',1,'RECORDING')"
        )
    paused = u.execute("TRY", 0)
    assert paused["outcome"] == "WAIT_SEAL" and paused["active"] == 1 and paused["backlog"] == 1
    with connect(env.edge) as c:
        c.execute("update local_session set state='ABORTED' where session_id='pending'")
    trial = u.execute("FAIL", 0)
    assert trial["outcome"] == "ROLLED_BACK" and trial["version"] == "1.1" and trial["backlog"] == 1
    assert trial["matched"] and trial["restorable"]
    assert submit(env, h, evidence)["integrity"] == "VERIFIED"
    assert u.status()["backlog"] == 0
    save("upgrade-recovery", dict(wait=paused, failed=trial, resumed=True))


def test_T17_02_release_signature_and_queue_preservation(warehouse3):
    env, h = warehouse3
    u = env.upgrade
    revision = u.status()["revision"]
    with pytest.raises(Problem, match="BAD_RELEASE"):
        u.execute("TRY", revision, signature=b"x" * 64)
    success = u.execute("TRY", revision)
    assert success["version"] == "1.2" and success["matched"]
    latest = make_session(env, h, "RC-02", label="upgrade-return")
    with pytest.raises(Problem, match="STALE_UPGRADE"):
        u.execute("ROLLBACK", revision)
    restored = u.execute("ROLLBACK", revision + 1)
    assert restored["backlog"] == 1 and restored["version"] == "1.1"
    assert submit(env, h, latest)["integrity"] == "VERIFIED"
    assert Update(env).status()["version"] == "1.1"
    save("upgrade-success", dict(upgraded=success, restored=restored, new_queue_resumed=True))


def test_T17_03_graph_parity_with_retractions(warehouse3):
    env, h = warehouse3
    rid = case(warehouse3, "graph-projection")[0]["return_id"]
    graph = env.graph_provider
    scope = ("DEMO", "SHOP-A", rid)
    with env.app.state.db.transaction("DEMO") as c:
        original = graph.compare(c, *scope)
        assert original["equal"] and original["baseline"]["ratio"]["numerator"] == 2
        earlier = datetime.now(UTC)
        relations.cancel(c, *scope, 2)
        stale = graph.compare(c, *scope, catchup=False)
        assert stale["selected"] == "networkx" and stale["reason"] == "LAG"
        after = graph.compare(c, *scope)
        assert after["equal"] and after["candidate"]["ratio"]["numerator"] == 1
        before = graph.compare(c, *scope, cutoff=earlier)
        assert before["equal"] and before["candidate"]["ratio"]["numerator"] == 2
        latest = graph.compare(c, *scope, node_limit=2)
        assert latest["truncated"] and latest["selected"] == "networkx"
        assert graph.compare(c, *scope, force_diff=True)["selected"] == "networkx"
        relations.withdraw(c, *scope, "address")
        revoked = graph.compare(c, *scope)
        assert revoked["equal"] and revoked["candidate"]["ratio"]["value"] is None
        assert not c.execute("select 1 from p3_projection where dataset=%s and slot=1", (rid,)).fetchone()
        with pytest.raises(Problem):
            graph.compare(c, *scope, hops=3)
        with pytest.raises(Problem):
            graph.compare(c, "T2", "SHOP-A", rid)
    save("provider-parity", dict(start=original, lag=stale, after=after, withdrawn=revoked))


def test_T17_03_switch_and_rollback_http(warehouse3):
    env, h = warehouse3
    rid = case(warehouse3, "read-pilot")[0]["return_id"]
    path = "/v3/migration"
    link = "/v2/returns/" + rid + "/assist/graph"
    old = h.get(link, headers=env.headers("lead")).json()

    def action(op, rev, status=200, user="lead", idem=None):
        r = h.post(
            path,
            headers=env.headers(user, idem or str(uuid4())),
            json=dict(action=op, rid=rid, revision=rev),
        )
        assert r.status_code == status, r.text
        return r.json()

    action("CANARY", 0, 403, "reviewer")
    action("CANARY", 0, 404, "otherTenant")
    token = str(uuid4())
    pilot = action("CANARY", 0, idem=token)
    assert pilot == action("CANARY", 0, idem=token)
    assert pilot["graph"]["selected"] == "projection"
    actual = h.get(link, headers=env.headers("lead")).json()
    assert actual["metrics"] == old["metrics"] and actual["provider"] == "projection"
    action("ROLLBACK_GRAPH", 0, 409)
    fallback = action("ROLLBACK_GRAPH", 1)
    assert fallback["graph"]["selected"] == "networkx"
    assert h.get(link, headers=env.headers("lead")).json()["provider"] == "networkx"
    assert h.get("/v1/returns/" + rid, headers=env.headers("lead")).is_success
    save("provider-api", dict(canary=pilot, rollback=fallback))


def test_T17_03_failure_disables_pilot_and_emergency_stop(warehouse3, monkeypatch):
    env, h = warehouse3
    rid = case(warehouse3, "read-unavailable")[0]["return_id"]
    graph = env.graph_provider
    scope = ("DEMO", "SHOP-A", rid)

    def outage(*args, **kwargs):
        raise RuntimeError("reader is offline")

    with env.app.state.db.transaction("DEMO") as c:
        assert graph.compare(c, *scope, enable=True, revision=0)["selected"] == "projection"
        with monkeypatch.context() as m:
            m.setattr(graph, "read", outage)
            result = graph.query(c, *scope)
            assert result["provider"] == "networkx"
        assert graph.query(c, *scope)["provider"] == "networkx"
        assert graph.compare(c, *scope, enable=True, revision=2)["selected"] == "projection"
    monkeypatch.setattr(relations, "query", outage)
    env.assist.enabled = False
    r = h.post(
        "/v3/migration",
        headers=env.headers("lead", str(uuid4())),
        json=dict(action="ROLLBACK_GRAPH", rid=rid, revision=3),
    )
    assert r.status_code == 200 and r.json()["graph"]["stopped"] is True
    assert h.get("/v1/returns/" + rid, headers=env.headers("lead")).is_success

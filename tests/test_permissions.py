from copy import deepcopy
from datetime import datetime, timedelta
from uuid import uuid4

import psycopg
import pytest


def shift(env, http):
    body = env.shift_body()
    r = http.post("/v1/shifts", json=body, headers=env.headers("picker", str(uuid4()), "ST-03"))
    assert r.status_code == 201, r.text
    return r.json()


def test_D04_dual_identity_and_lifetime(env, http):
    from edge.ticket import Offline

    for who, device in [("picker", None), ("picker", "RC-02"), ("adapter", "ST-03")]:
        r = http.post("/v1/shifts", json=env.shift_body(), headers=env.headers(who, str(uuid4()), device))
        assert r.status_code in (401, 403)
    packet = shift(env, http)
    offline = Offline(env.ticket_key, "DEMO", "ST-03", env.boot, env.config_hash)
    offline.install(packet, 5000)
    assert offline.can_start("picker", env.boot, 5001)
    assert not offline.can_start("other", env.boot, 5001)
    assert not offline.can_start("picker", str(uuid4()), 5100)
    assert not offline.can_start("picker", env.boot, 4000)
    assert not offline.can_start("picker", env.boot, 7205000)
    assert offline.allowed("SEAL", "picker", env.boot, 7205001, active=True)
    assert not offline.allowed("EXPORT", "picker", env.boot, 5001, active=True)
    now = deepcopy(packet)
    now["body"]["actor_id"] = "other"
    with pytest.raises(ValueError):
        offline.install(now, 6000)
    h = env.headers("picker", str(uuid4()), "ST-03")
    status = http.get("/edge/v1/station", headers=h)
    assert status.status_code == 200 and status.json()["station_id"] == "ST-03"
    assert status.json()["expires_at"] == packet["body"]["expires_at"]


def test_D04_revoke_offline_sessions(env, http):
    from edge.db import connect
    from edge.ticket import Offline, reconcile

    packet = shift(env, http)
    gate = Offline(env.ticket_key, "DEMO", "ST-03", env.boot, env.config_hash)
    gate.install(packet, 5000)
    ticket = packet["body"]["shift_ticket_id"]
    start = datetime.fromisoformat(packet["body"]["not_before"])
    with psycopg.connect(env.owner) as c:
        c.execute(
            "update ship_p1.shift_ticket set revoked_at=%s where ticket_id=%s",
            (start + timedelta(minutes=20), ticket),
        )
    recheck = http.get("/v1/shifts/" + ticket, headers=env.headers("picker", None, "ST-03"))
    assert recheck.status_code == 200 and recheck.json()["status"] == "REVOKED"
    with connect(env.edge) as c:
        for i in (1, 2, 3):
            c.execute(
                "insert into local_session values('DEMO',?,'ST-03',?,?,?,1,1,'SEALED')",
                (f"s{i}", f"e{i}", ticket, env.boot),
            )
            c.execute(
                "insert into local_asset values('DEMO',?,'a',1,?,1,?,'HASHED')",
                (f"e{i}", f"e{i}/original", "a" * 64),
            )
        rows = [("s1", 6000, 24000), ("s2", 1600000, 1609000), ("s3", 50000, 1500000)]
        assert reconcile(c, gate, rows, recheck.json()) == {"s1": "CLEAR", "s2": "REVIEW", "s3": "REVIEW"}
        assert c.execute(
            "select count(*) from local_asset where rel_path like '%/original'"
        ).fetchone() == (3,)
        assert c.execute("select state from local_session where session_id='s2'").fetchone() == (
            "QUARANTINED",
        )
        assert not gate.can_start("picker", env.boot, 2300000)


@pytest.mark.parametrize("override", [{"aud": "wrong"}, {"iss": "other"}, {"exp": 1}, {"tenant": ""}])
def test_D04_reject_bad_jwt(env, http, override):
    h = env.headers("picker", None, "ST-03", claims=override)
    assert http.get("/edge/v1/station", headers=h).status_code == 401


def test_D04_reject_cross_warehouse_or_replay(env, http):
    h = env.headers("picker", str(uuid4()), "ST-03")
    bad = env.shift_body()
    bad["config_sha256"] = "0" * 64
    assert http.post("/v1/shifts", headers=h, json=bad).status_code == 409
    h = env.headers("picker", str(uuid4()), "ST-03")
    first = http.post("/v1/shifts", headers=h, json=env.shift_body())
    assert first.status_code == 201
    with psycopg.connect(env.owner, autocommit=True) as c:
        c.execute("update ship_p1.role_scope set revoked_at=clock_timestamp() where actor_id='picker'")
        try:
            assert http.post("/v1/shifts", headers=h, json=env.shift_body()).status_code == 403
        finally:
            c.execute("update ship_p1.role_scope set revoked_at=null where actor_id='picker'")


def test_D05_lease_takeover_and_limits(env):
    from worker.claim import Queue

    queue = Queue(env.dsns["worker"], "DEMO")
    with psycopg.connect(env.owner, autocommit=True) as c:
        c.execute(
            "insert into ship_p1.job (tenant_id,job_id,kind,business_key,input_ref,state) values ('DEMO',%s,'PROBE','key','{}','WAIT')",
            (uuid4(),),
        )
        a = queue.claim("PROBE", "one", 60)
        assert queue.heartbeat(a, 60)
        assert queue.claim("PROBE", "two", 60) is None
        c.execute(
            "update ship_p1.job set lease_until=clock_timestamp()-interval '1 second' where kind='PROBE'"
        )
        b = queue.claim("PROBE", "two", 60)
        assert b["lease_epoch"] == a["lease_epoch"] + 1
        assert not queue.finish(a) and not queue.heartbeat(a, 60)
        assert queue.fail(b, "temporary", limit=2)
        assert c.execute("select state from ship_p1.job where kind='PROBE'").fetchone() == ("FAILED",)


def test_D05_external_anchor_and_chain_tail(env, http):
    from core.audit import audit_rows, validate_chain
    from tests.test_service import order, push
    from worker.anchor import anchor_once

    assert push(http, env, order("an1")).status_code == 200
    assert push(http, env, order("an2")).status_code == 200
    anchor = anchor_once(env.dsns["anchor"], "DEMO", env.vault, env.anchor_sign)
    logs = audit_rows(env.dsns["inspector"], "DEMO")
    assert validate_chain(logs, anchor, env.anchor_sign.public_key(), "DEMO")["anchored"] == len(logs)
    with pytest.raises(ValueError, match="tail"):
        validate_chain(logs[:-1], anchor, env.anchor_sign.public_key(), "DEMO")
    data = deepcopy(logs)
    data[1]["actor_id"] = "edited"
    with pytest.raises(ValueError):
        validate_chain(data, anchor, env.anchor_sign.public_key(), "DEMO")
    assert list(env.vault.glob("*.json"))
    with psycopg.connect(env.dsns["api"]) as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("delete from ship_p1.anchor")

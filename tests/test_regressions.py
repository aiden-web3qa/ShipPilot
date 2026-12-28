from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import psycopg
import pytest

from tests.test_permissions import shift
from tests.test_service import find, order, push


def test_D02_baseline_checker():
    import runpy

    runpy.run_path("tests/fixtures/12_check_contract.py", run_name="__main__")


def test_D03_unfinished_session_stops_upgrade(tmp_path):
    from edge.db import connect, migrate

    p = tmp_path / "v11.db"
    migrate(p, 11)
    with connect(p) as c:
        c.execute("insert into local_session values('t','s','st','ev','tk','boot',1,1,'RECORDING')")
    with pytest.raises(RuntimeError):
        migrate(p)
    with connect(p) as c:
        assert c.execute("pragma user_version").fetchone()[0] == 11


def test_D02_production_refuses_substitute(env):
    from dataclasses import replace

    from core.app import create_app

    with pytest.raises(ValueError):
        create_app(replace(env.settings, environment="production"), env.deps)


def test_D02_contract_only_describes_live_routes(http):
    from openapi_spec_validator import validate

    spec = http.get("/openapi.json").json()
    validate(spec)
    assert spec["paths"]["/v1/exports"]["post"]["operationId"] == "requestExport"
    assert http.post("/v1/exports", json={}).status_code in (401, 403)
    assert http.get("/lab/state").status_code == 403
    assert http.get("/lab/state", headers={"X-Lab-Key": "wrong"}).status_code == 403
    assert (
        http.get(
            "/lab/state", headers={"X-Lab-Key": "wrong", "Origin": "https://untrusted.invalid"}
        ).status_code
        == 403
    )


def test_D04_ticket_cannot_be_restarted_or_extended(http, env):
    from edge.ticket import Offline

    packet = shift(env, http)
    gate = Offline(env.ticket_key, "DEMO", "ST-03", env.boot, env.config_hash)
    gate.install(packet, 5000)
    gate.install(packet, 3000000)
    assert not gate.can_start("picker", env.boot, 7205000)
    tamper = deepcopy(packet)
    tamper["body"]["expires_at"] = "2031-01-01T00:00:00.000Z"
    with pytest.raises(ValueError):
        gate.install(tamper, 10)
    bad = Offline(env.ticket_key, "DEMO", "RC-02", env.boot, env.config_hash)
    with pytest.raises(ValueError):
        bad.install(packet, 5000)
    with pytest.raises(ValueError):
        gate.install(packet, 50, authenticated_at=datetime.now(UTC) + timedelta(days=1))


def test_D05_chain_anchor_job_and_scheduling(env, http):
    from core.audit import audit_rows
    from worker.anchor import run_pending

    push(http, env, order("auditz"))
    assert run_pending(env.dsns, "DEMO", env.vault, env.anchor_sign)["body"]["count"] == len(
        audit_rows(env.dsns["inspector"], "DEMO")
    )
    assert run_pending(env.dsns, "DEMO", env.vault, env.anchor_sign) is None
    with psycopg.connect(env.owner) as c:
        assert not c.execute(
            "select 1 from ship_p1.job where tenant_id='DEMO' and kind='ANCHOR' and state<>'DONE'"
        ).fetchall()


def test_D05_torn_atomic_command(http, env):
    bad = order("denied")
    idem = str(uuid4())
    assert push(http, env, bad, idem=idem).status_code == 200
    with psycopg.connect(env.owner, autocommit=True) as c:
        c.execute("update ship_p1.role_scope set revoked_at=clock_timestamp() where actor_id='adapter'")
        try:
            assert push(http, env, bad, idem=idem).status_code == 403
        finally:
            c.execute("update ship_p1.role_scope set revoked_at=null where actor_id='adapter'")
        assert (
            c.execute(
                "select count(*) from ship_p1.audit_log where actor_id='adapter' and action='ACCESS_DENIED'"
            ).fetchone()[0]
            >= 1
        )


def test_D06_two_parcels_reverse_lookup(env, http):
    a = order("orig")
    a["packages"] += order("second")["packages"]
    assert push(http, env, a).json()["status"] == "APPLIED"
    with psycopg.connect(env.owner) as c:
        c.execute("set local search_path=ship_p1,pg_catalog")
        c.execute("""insert into return_case(tenant_id,return_id,platform,shop_id,external_return_no,order_id,kind,status,expected_tracking,reason_code)
          values ('DEMO','R-2','DEMO','SHOP-A','02','Oorig','RETURN_REFUND','WAIT_RETURN','["IN-0011"]','TEST')""")
        c.execute("insert into return_line values('DEMO','R-2','Oorig','Lsecond',1,1,0,0)")
        c.execute("update parcel_line set reserved=1 where tenant_id='DEMO' and package_line_id='Lsecond'")
    assert [
        row["package_id"] for row in find(http, env, "IN-0011", purpose="RETURN").json()["candidates"]
    ] == ["Psecond"]
    assert not find(http, env, "IN-0011", "pickerB", purpose="RETURN").json()["candidates"]
    assert not find(http, env, "IN-0011").json()["candidates"]


def test_D06_snapshot_omission_and_replay_after_change(env, http):
    old = order("move", tracking="001122")
    assert push(http, env, old).status_code == 200
    b = deepcopy(old)
    b["source_version"] = 2
    b["event_id"] = str(uuid4())
    b["packages"] = order("newplace", tracking="005555")["packages"]
    assert push(http, env, b).json()["status"] == "APPLIED"
    assert not find(http, env, "001122").json()["candidates"]
    assert find(http, env, "005555").json()["candidates"][0]["package_id"] == "Pnewplace"
    assert push(http, env, old).json()["status"] == "DUPLICATE"
    assert not find(http, env, "001122").json()["candidates"]


def test_D06_isolation_rejects_ambiguous_barcodes(http, env):
    assert push(http, env, order("a1", tracking="011110")).status_code == 200
    assert push(http, env, order("a2", tracking="011110")).status_code == 200
    out = find(http, env, "011110").json()
    assert len(out["candidates"]) == 2
    assert {v["scan_tail"] for v in out["candidates"]} == {"1110"}

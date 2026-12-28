from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest


def key():
    return str(uuid4())


def order(tag="1", shop="SHOP-A", tracking="000081"):
    return dict(
        event_id=key(),
        source="SYNTHETIC",
        platform="DEMO",
        shop_id=shop,
        order_id="O" + tag,
        external_order_no="EXT" + tag,
        source_version=1,
        occurred_at="2026-11-30T10:00:00.000Z",
        packages=[
            dict(
                package_id="P" + tag,
                carrier="TEST",
                tracking_no=tracking,
                lines=[
                    dict(
                        package_line_id="L" + tag,
                        sku_id="B01",
                        sku_category="BERRY",
                        batch_id=None,
                        quantity=2,
                        unit="BOX",
                    )
                ],
            )
        ],
    )


def push(http, env, item, who="adapter", idem=None):
    return http.post("/v1/orders/events", json=item, headers=env.headers(who, idem or key()))


def find(http, env, code="000081", who="picker", shop=None, purpose="SHIPMENT"):
    return http.post(
        "/v1/parcels/lookup",
        json={"scan_value": code, "carrier": "TEST", "shop_id": shop, "purpose": purpose},
        headers=env.headers(who, key()),
    )


def test_D03_real_migration_and_permissions(env):
    with psycopg.connect(env.owner) as c:
        tables = c.execute(
            "select count(*),count(*) filter(where rowsecurity) from pg_tables where schemaname='ship_p1'"
        ).fetchone()
        assert tables and tables[0] == tables[1] and tables[0] >= 42
        c.execute(
            "insert into ship_p1.sale_order values ('T2','hidden','DEMO','SHOP-A','hidden',1,clock_timestamp())"
        )
    for role in ["api", "inspector"]:
        with psycopg.connect(env.dsns[role], autocommit=True) as c:
            assert (
                not c.execute("select * from ship_p1.sale_order").fetchall()
                if role == "api"
                else not c.execute("select * from ship_p1.audit_log").fetchall()
            )
            for verb in [
                "UPDATE ship_p1.audit_log SET actor_id=actor_id",
                "DELETE FROM ship_p1.audit_log",
                "TRUNCATE ship_p1.audit_log",
                "SET ROLE ship_owner",
            ]:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    c.execute(verb)
    with psycopg.connect(env.dsns["api"]) as c:
        c.execute("set local app.tenant_id='T2'")
        assert c.execute("select order_id from ship_p1.sale_order where order_id='hidden'").fetchone() == (
            "hidden",
        )
        c.commit()
        assert c.execute("select order_id from ship_p1.sale_order").fetchone() is None


def test_D03_quota_and_rollback(env):
    with psycopg.connect(env.owner, autocommit=True) as c:
        cur = c.execute(Path("db/pg/smoke.sql").read_text(encoding="utf8"))
        checks = []
        while True:
            if cur.description:
                checks.extend(cur.fetchall())
            if not cur.nextset():
                break
        assert ("PASS", 0, 1, "CANCELLED", 2) in checks
        assert not c.execute("select 1 from ship_p1.sale_order where tenant_id='demo'").fetchall()


def test_D06_import_contract_and_second_box(http, env):
    from lab.replay import Tape

    x = deepcopy(Tape().steps[0])
    item = x["body"]
    idem = key()
    r = push(http, env, item, idem=idem)
    assert r.status_code == 200 and r.json() == x["response"], r.text
    assert push(http, env, item, idem=idem).json() == r.json()
    assert push(http, env, item).json()["status"] == "DUPLICATE"
    changed = deepcopy(item)
    changed["source_version"] = 2
    changed["event_id"] = key()
    changed["packages"].append(order("-02", tracking="000099")["packages"][0])
    assert push(http, env, changed).json()["status"] == "APPLIED"
    r = find(http, env, "000099")
    assert r.json()["candidates"] == [
        dict(order_id="O-2601", package_id="P-02", return_id=None, scan_tail="0099", source_version=2)
    ]
    assert "000099" not in r.text
    with psycopg.connect(env.owner) as c:
        assert c.execute(
            "select package_line_id from ship_p1.parcel_line where tenant_id='DEMO' and package_id='P-02'"
        ).fetchall() == [("L-02",)]


def test_D06_shop_and_tenant_scope(http, env):
    a = order("same", tracking="000007")
    b = order("other", "SHOP-B", "000007")
    b["external_order_no"] = a["external_order_no"]
    for event, who in [(a, "adapter"), (b, "adapterB"), (a, "otherTenant")]:
        assert push(http, env, event, who).json()["status"] == "APPLIED"
    assert push(http, env, b).status_code == 403
    for who, orders in [
        ("picker", {"Osame"}),
        ("pickerB", {"Oother"}),
        ("both", {"Oother", "Osame"}),
        ("otherPicker", {"Osame"}),
    ]:
        assert {r["order_id"] for r in find(http, env, "000007", who).json()["candidates"]} == orders
    denial = find(http, env, "000007", "picker", "SHOP-B")
    assert denial.status_code == 403 and "Oother" not in denial.text
    conflict = order("other", tracking="002222")
    assert push(http, env, conflict).json()["status"] == "REVIEW"
    assert not find(http, env, "002222").json()["candidates"]
    assert http.post("/v1/parcels/lookup", json={}).status_code == 401


def test_D06_versions_history_tombstone_and_quota(http, env):
    a = order("ver", tracking="oldV")
    assert push(http, env, a).json()["status"] == "APPLIED"

    def version(n, barcode):
        e = deepcopy(a)
        e.update(event_id=key(), source_version=n)
        e["packages"][0]["tracking_no"] = barcode
        return e

    for v, s, expected in [
        (1, "alt", "REVIEW"),
        (4, "late", "REVIEW"),
        (2, "newV", "APPLIED"),
        (1, "oldV", "STALE"),
        (2, "newV", "DUPLICATE"),
    ]:
        assert push(http, env, version(v, s)).json()["status"] == expected
    assert not find(http, env, "oldV").json()["candidates"]
    with psycopg.connect(env.owner) as c:
        c.execute(
            "update ship_p1.parcel_line set reserved=2 where tenant_id='DEMO' and package_line_id='Lver'"
        )
        assert c.execute("select count(*) from ship_p1.order_history where order_id='Over'").fetchone() == (
            2,
        )
    e = version(3, "new3")
    e["packages"][0]["lines"][0]["quantity"] = 1
    assert push(http, env, e).json()["status"] == "REVIEW"
    assert find(http, env, "newV").json()["candidates"][0]["source_version"] == 2
    e = version(3, "unused")
    e["packages"] = order("swap")["packages"]
    assert push(http, env, e).json()["status"] == "REVIEW"


def test_D05_concurrent_idempotency(http, env):
    a = order("samekey")
    idem = key()
    b = Barrier(5)

    def send(i):
        b.wait(timeout=8)
        return push(http, env, deepcopy(a), idem=idem)

    with ThreadPoolExecutor(max_workers=5) as ex:
        rs = list(ex.map(send, range(5)))
    assert all(x.status_code == 200 and x.json()["status"] == "APPLIED" for x in rs)
    assert len({x.headers["x-request-id"] for x in rs}) == 5
    a["packages"][0]["lines"][0]["quantity"] = 3
    assert push(http, env, a, idem=idem).status_code == 409
    assert push(http, env, a).json()["status"] == "REVIEW"
    with psycopg.connect(env.owner) as c:
        assert c.execute(
            "select count(*) from ship_p1.outbox where resource_id='Osamekey' and event_type='ORDER_APPLIED'"
        ).fetchone() == (1,)
        assert c.execute(
            "select count(*) from ship_p1.command_log where idem_key=%s", (idem,)
        ).fetchone() == (1,)
        assert c.execute(
            "select count(*) from ship_p1.parcel_line where package_line_id='Lsamekey' and qty=2"
        ).fetchone() == (1,)


def test_D05_concurrent_events_and_rollback(http, env):
    with ThreadPoolExecutor(max_workers=4) as ex:
        rs = list(ex.map(lambda i: push(http, env, order("audit" + str(i))), range(8)))
    assert all(r.status_code == 200 for r in rs)
    # Force a real failure after mutation. Remove the test-only constraint even on failure.
    with psycopg.connect(env.owner, autocommit=True) as c:
        c.execute(
            "alter table ship_p1.outbox add constraint fault_injection check (resource_id <> 'Orollback')"
        )
        try:
            bad = push(http, env, order("rollback"))
            assert bad.status_code == 503
            assert c.execute(
                "select count(*) from ship_p1.sale_order where order_id='Orollback'"
            ).fetchone() == (0,)
            assert c.execute(
                "select count(*) from ship_p1.audit_log where resource_id='Orollback'"
            ).fetchone() == (0,)
        finally:
            c.execute("alter table ship_p1.outbox drop constraint fault_injection")


def test_D06_bad_frames(http, env):
    for field, value in [("tenant_id", "T2"), ("source_version", 0), ("packages", [])]:
        a = order("bad")
        a[field] = value
        assert push(http, env, a).status_code == 422
    a = order("bad")
    a["packages"] *= 2
    assert push(http, env, a).status_code == 422
    r = http.post("/v1/orders/events", content='{"a":1,"a":2}', headers=env.headers("adapter", key()))
    assert r.status_code == 422
    a = order("bad")
    a["source"] = "UNKNOWN"
    assert push(http, env, a).status_code == 403
    assert http.get("/readyz").status_code == 200


def test_D06_contract_metadata(http, env):
    s = http.get("/openapi.json").json()
    for path, m, op in [
        ("/v1/shifts", "post", "issueShift"),
        ("/v1/shifts/{ticket_id}", "get", "recheckShift"),
        ("/edge/v1/station", "get", "readStation"),
        ("/v1/orders/events", "post", "pushOrder"),
        ("/v1/parcels/lookup", "post", "lookupParcel"),
    ]:
        assert s["paths"][path][m]["operationId"] == op
    assert s["paths"]["/v1/returns"]["post"]["operationId"] == "openReturn"
    assert s["paths"]["/v1/returns"]["get"]["operationId"] == "returnQueue"
    assert s["paths"]["/v1/exports"]["post"]["operationId"] == "requestExport"

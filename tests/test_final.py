import runpy
from uuid import uuid4

import psycopg

from tests.test_permissions import shift
from tests.test_service import order, push


def test_D03_edge_supplied_examples():
    runpy.run_path("tests/fixtures/edge_smoke.py", run_name="__main__")


def test_D03_read_only_inventory(tmp_path):
    from edge.db import inspect_database, migrate

    path = tmp_path / "simulation.db"
    migrate(path)
    assert inspect_database(path) == {"version": 12, "files": [], "backlog": 0}


def test_D05_different_resources_same_key(http, env):
    idem = str(uuid4())
    assert push(http, env, order("k1"), idem=idem).json()["status"] == "APPLIED"
    assert push(http, env, order("k2"), idem=idem).json()["status"] == "APPLIED"


def test_D05_stale_replay_never_picks_different_parcel(http, env):
    tracking = "0081249"
    assert push(http, env, order("a-replay", tracking=tracking)).is_success
    body = dict(scan_value=tracking, carrier="TEST", shop_id="SHOP-A", purpose="SHIPMENT")
    h = env.headers("picker", str(uuid4()))
    one = http.post("/v1/parcels/lookup", json=body, headers=h)
    assert len(one.json()["candidates"]) == 1
    assert push(http, env, order("a-later", tracking=tracking)).is_success
    repeat = http.post("/v1/parcels/lookup", json=body, headers=h)
    assert repeat.status_code == 409 and repeat.json()["code"] == "CANDIDATES_CHANGED"


def test_D05_authoritative_denial_and_atomic_failure(env, http):
    from core.audit import audit_rows

    old = len(audit_rows(env.dsns["inspector"], "DEMO"))
    with psycopg.connect(env.owner, autocommit=True) as c:
        c.execute(
            "alter table ship_p1.audit_log add constraint simulate_failure check(resource_id<>'Oaudit_fault')"
        )
        try:
            assert push(http, env, order("audit_fault")).status_code == 503
            assert not c.execute(
                "select * from ship_p1.sale_order where order_id='Oaudit_fault'"
            ).fetchone()
            assert not c.execute("select * from ship_p1.outbox where resource_id='Oaudit_fault'").fetchone()
            assert old == len(audit_rows(env.dsns["inspector"], "DEMO"))
        finally:
            c.execute("alter table ship_p1.audit_log drop constraint simulate_failure")


def test_D05_signer_outside_sql_transaction(env, http):
    from worker.anchor import anchor_once

    class Signer:
        def public_key(self):
            return env.anchor_sign.public_key()

        def sign(self, data):
            with psycopg.connect(env.owner) as c:
                assert not c.execute(
                    "select 1 from pg_stat_activity where usename='lab_anchor' and xact_start is not null"
                ).fetchone()
            return env.anchor_sign.sign(data)

    shift(env, http)
    assert anchor_once(env.dsns["anchor"], "DEMO", env.vault, Signer())["body"]["count"] > 0


def test_D06_shopper_cannot_forge_source(env, http):
    from copy import deepcopy

    item = order("bind")
    for f in ["actor_id", "permission", "tenant_id"]:
        fake = deepcopy(item)
        fake[f] = "DEMO"
        assert push(http, env, fake).status_code == 422
    assert push(http, env, item, "picker").status_code == 403


def test_D06_initial_quantity(env, http):
    item = order("quantity")
    item["packages"][0]["lines"][0]["quantity"] = 1
    assert push(http, env, item).json()["status"] == "APPLIED"
    with psycopg.connect(env.owner) as c:
        assert c.execute(
            "select qty,reserved,consumed from ship_p1.parcel_line where package_line_id='Lquantity'"
        ).fetchone() == (1, 0, 0)

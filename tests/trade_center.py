"""WH1 v1.3.0. Only synthetic records, fresh temporary PostgreSQL databases and loopback HTTP."""

import json
import os
import time
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
import pytest

from lab.cluster import temporary
from lab.server import serve
from pilot import persist_pg as pg
from pilot import trade_schema
from pilot.persist_service import Repository, locked
from pilot.trade_write import SCENARIOS, generate
from tools.trade_walk import team


def action(client, name, status=200, command=None, **kw):
    key = command or str(uuid4())
    r = client.post(
        "/orders/actions", headers={"Idempotency-Key": key}, json=dict(action=name, command_id=key, **kw)
    )
    assert r.status_code == status, (name, r.status_code, r.text[:160])
    return r.json()


def get(client, kind, status=200, **kw):
    r = client.get("/orders/" + kind, params=kw)
    assert r.status_code == status, (kind, r.status_code, r.text[:160])
    return r.json()


@pytest.fixture(scope="module")
def shop(tmp_path_factory):
    home = tmp_path_factory.mktemp("trade")
    clients = {}
    with locked(home), Repository(home).live() as env, serve(env.app) as url, ExitStack() as stack:
        users = team(env)
        for role, info in users.items():
            client = stack.enter_context(
                httpx.Client(
                    base_url=url,
                    trust_env=False,
                    timeout=240,
                    headers={"X-Workbench": "1", "Origin": url, "Sec-Fetch-Site": "same-origin"},
                )
            )
            assert client.post("/identity/login", json=info).status_code == 200
            client.headers["X-User"] = info["username"]
            clients[role] = client
        m = clients["manage"]
        assert get(m, "summary")["ready"] is False
        assert get(m, "list", 409, source="SIM")["code"] == "ORDER_EMPTY"
        key = str(uuid4())
        t = time.perf_counter()
        actual = action(m, "generate", command=key, seed=773, end_day="2026-06-01")
        elapsed = time.perf_counter() - t
        assert actual["volume"] == 100000 and not actual["replayed"]
        clients.update(repo=env.repo, creation_key=key, elapsed=elapsed)
        yield clients


def listing(client, **params):
    return get(client, "list", source="SIM", **params)


def detail(client, oid):
    return get(client, "detail", source="SIM", id=oid)


def test_ledger_totals(shop):
    m = shop["manage"]
    s = get(m, "summary")
    assert s["orders"] == 100000 and s["cases"] == 10000 and s["buyers"] == 30000
    assert s["staff"] == 30 and len(s["shops"]) == 5 and len(s["skus"]) == 200
    assert sum(t["orders"] for t in s["shops"]) == 100000
    assert s["simulated"] and not s["production_open"]
    with psycopg.connect(shop["repo"].env.owner) as c:
        c.execute("set local timezone='Asia/Shanghai'")
        result = c.execute("""select count(distinct ordered::date),count(distinct buyer),
          count(distinct sku),count(distinct batch),sum(quantity*price) from
          ship_trade.trade_order o join ship_trade.trade_line l on o.id=l.oid
          join (select id, cents as price from ship_trade.trade_sku) s on s.id=l.sku""").fetchone()
        assert result[:3] == (180, 30000, 200)
        assert sum(t["cents"] for t in s["shops"]) == result[4]
        assert c.execute(
            "select count(*) from ship_p1.sale_order where order_id like 'MO-%'"
        ).fetchone() == (0,)
    times = []
    for q in ("MO-00000001", "SIM-S00000001", "MA-00000001", "SIM-R00000001"):
        t = time.perf_counter()
        assert listing(m, q=q)["items"][0]["id"] == 1
        times.append(round((time.perf_counter() - t) * 1000, 1))
    if os.getenv("TRADE_METRICS"):
        Path(os.environ["TRADE_METRICS"]).write_text(
            json.dumps(
                dict(
                    seconds=round(shop["elapsed"], 3),
                    orders=s["orders"],
                    claims=s["cases"],
                    stores=len(s["shops"]),
                    staff=s["staff"],
                    buyers=s["buyers"],
                    days=result[0],
                    skus=result[2],
                    batches=result[3],
                    search_ms=times,
                    simulated=True,
                ),
                indent=2,
            ),
            "utf8",
        )


def test_short_delivery(shop):
    d = detail(shop["manage"], 1)
    assert d["net"] == 2500 and d["cases"][0]["net"] == 1500
    assert d["lines"][0]["name"] == "红富士苹果" and d["cases"][0]["other"] == 0
    assert d["cases"][0]["arrived"] > d["cases"][0]["opened"] > d["signed"] > d["sent"] > d["ordered"]


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_each_scenario(shop, scenario):
    m = shop["manage"]
    found = listing(m, scenario=scenario)
    assert found["total"] == (2000 if scenario == "REPEAT" else 1000)
    d = detail(m, found["items"][0]["id"])
    case = d["cases"][0]
    assert case["scenario"] == scenario
    if scenario in ("ONLY", "SHADOW", "PARTIAL", "REPEAT"):
        assert case["kind"] == "REFUND" and case["net"] is None
    if scenario == "PARTIAL":
        assert len(d["cases"]) == 2 and 0 < d["remaining"] < d["cents"]
    if scenario == "REPEAT":
        assert d["history"]
    if scenario == "SWAP":
        assert "品种" in case["condition"]
    if scenario == "BRUISE":
        assert "压痕" in case["condition"]
    if scenario == "MIXED":
        assert case["other"] == 200 and d["net"] - case["net"] == 200


@pytest.mark.parametrize("role", ["shipping", "returns", "service", "risk", "manage"])
def test_field_visibility(shop, role):
    client = shop[role]
    summary = get(client, "summary")
    info = detail(client, 1)
    row = listing(client, q="1")["items"][0]
    money = role not in {"shipping", "returns"}
    assert ("buyer" in info) == money and ("history" in info) == money
    assert all(
        ("cents" in item) == money
        for item in (info, row, info["lines"][0], info["cases"][0], summary["skus"][0], summary["shops"][0])
    )
    assert ("audit" in summary) == ("events" in info) == (role == "manage")
    if not money:
        get(client, "list", 403, source="SIM", q="MC-01")


@pytest.mark.parametrize(
    "role,name",
    [
        ("ops", "generate"),
        ("risk", "create"),
        ("service", "dispatch"),
        ("shipping", "review"),
        ("returns", "claim"),
        ("service", "receive"),
        ("shipping", "generate"),
    ],
)
def test_write_permissions(shop, role, name):
    assert action(shop[role], name, 403)["code"] == "ORDER_DENIED"


def test_scoped_session(shop):
    get(shop["ops"], "summary", 403)
    with httpx.Client(base_url=shop["manage"].base_url, trust_env=False) as client:
        get(client, "summary", 401)
    assert shop["manage"].get("/orders/list?source=SIM&source=DESK").status_code == 422
    assert shop["manage"].post("/orders/actions", json={}).status_code == 422
    assert (
        shop["manage"].get("/orders/detail?source=SIM&id=1", headers={"X-User": "wrong"}).status_code == 401
    )
    get(shop["manage"], "detail", 404, source="SIM", id=9832211)


def test_idempotent_batch(shop):
    m = shop["manage"]
    key = shop["creation_key"]
    assert action(m, "generate", command=key, seed=773, end_day="2026-06-01")["replayed"]
    assert (
        action(m, "generate", 409, command=key, seed=774, end_day="2026-06-01")["code"] == "ORDER_CONFLICT"
    )
    assert action(m, "generate", 409, seed=773, end_day="2026-06-01")["code"] == "ORDER_EXISTS"


@pytest.mark.parametrize(
    "params",
    [
        dict(page="0"),
        dict(page="1000000"),
        dict(shop=6),
        dict(sku=201),
        dict(q="x" * 101),
        dict(begin="2025-02-30"),
        dict(end="2024-05-01", begin="2025-01-09"),
        dict(state="9"),
        dict(scenario="OTHER"),
        dict(tenant="T2"),
        dict(action="dispatch"),
    ],
)
def test_invalid_search(shop, params):
    get(shop["manage"], "list", 422, source="SIM", **params)


def test_search_pages_and_history(shop):
    m = shop["manage"]
    p, q = listing(m), listing(m, page=2)
    assert len({d["id"] for d in p["items"] + q["items"]}) == 40
    assert not listing(m, q="不存在的商品")["items"]
    assert listing(m, q="红富士苹果", sku=1, shop=3)["total"] > 0
    assert listing(m, q="SKU-001")["total"] == listing(m, sku="1")["total"]
    assert listing(m, begin="2026-06-01", end="2026-06-01")["total"] > 0
    assert listing(m, state="PENDING")["total"] > 0
    assert listing(m, state="AFTER")["total"] == 9000
    assert listing(m, state="PENDING", scenario="PARTIAL")["total"] < 1000


def test_old_ledger_tenant_filter(shop):
    m = shop["manage"]
    with psycopg.connect(shop["repo"].env.owner) as c:
        c.execute("""insert into ship_p1.sale_order values
            ('DEMO','READ-1','p','SHOP-A','980',1,now()),('DEMO','READ-2','p','SHOP-B','981',1,now()),
            ('T2','READ-3','p','SHOP-A','982',1,now())""")
        c.execute("insert into ship_p1.parcel values('DEMO','pk','READ-1','快递','1234567888',1)")
    assert get(m, "list", source="DESK", q="1234567888")["items"][0]["id"] == "READ-1"
    assert get(m, "list", source="DESK")["total"] == 1
    assert get(m, "detail", source="DESK", id="READ-1")["lines"][0]["tail"] == "7888"
    for oid in ("READ-2", "READ-3"):
        get(m, "detail", 404, source="DESK", id=oid)
    action(m, "dispatch", 422, oid="READ-1", revision=1)


@pytest.mark.parametrize(
    "change",
    [
        dict(shop=0),
        dict(buyer=True),
        dict(buyer=30001),
        dict(lines=[]),
        dict(lines=[dict(sku=3, quantity=2)] * 2),
        dict(lines=[dict(sku=4, quantity=0)]),
        dict(lines=[dict(sku=201, quantity=1)]),
        dict(cents=1),
        dict(address="禁用字段"),
    ],
)
def test_unsafe_creation(shop, change):
    values = dict(shop=1, buyer=2, lines=[dict(sku=1, quantity=1)])
    action(shop["manage"], "create", 422, **(values | change))


def test_manual_round_trip(shop):
    m = shop["manage"]
    ticket = str(uuid4())
    values = dict(shop=1, buyer=1, lines=[dict(sku=1, quantity=1), dict(sku=51, quantity=2)])
    first = action(shop["service"], "create", command=ticket, **values)
    oid = first["oid"]
    assert action(shop["service"], "create", command=ticket, **values)["replayed"]
    assert action(m, "create", 409, command=ticket, **values)["code"] == "ORDER_CONFLICT"
    action(m, "sign", 409, oid=oid, revision=1)
    action(shop["shipping"], "dispatch", oid=oid, revision=1)
    action(m, "dispatch", 409, oid=oid, revision=1)
    action(shop["shipping"], "sign", oid=oid, revision=2)
    ship = detail(m, oid)
    assert ship["net"] == 7500 and ship["ice"] == 300 and ship["wrap"] == 200
    claim = action(shop["service"], "claim", oid=oid, revision=3, scenario="SHORT", cents=500)
    cid = claim["cid"]
    assert (
        action(m, "claim", 409, oid=oid, revision=4, scenario="ONLY", cents=ship["cents"])["code"]
        == "ORDER_AMOUNT"
    )
    action(m, "claim", 409, oid=oid, revision=4, scenario="MIXED", cents=500)
    action(m, "review", 409, oid=oid, cid=cid, revision=4)
    action(m, "receive", 404, oid=oid, cid=1, revision=4)
    intake = dict(oid=oid, cid=cid, revision=4, condition="缺件", gross=6600, other=100)
    action(m, "receive", 422, wrap=6599, **intake)
    action(shop["returns"], "receive", wrap=500, **intake)
    action(shop["risk"], "review", oid=oid, cid=cid, revision=5)
    action(m, "review", 409, oid=oid, cid=cid, revision=6)
    result = detail(m, oid)
    assert result["cases"][0]["net"] == 6000 and result["remaining"] == result["cents"] - 500
    assert result["cases"][0]["state"] == "REVIEWED" and result["revision"] == 6
    assert len(result["events"]) == 6 and result["events"][0]["actor"] == "traderisk"
    assert listing(m, state="MANUAL")["items"][0]["id"] == oid


def test_guarded_generation(shop):
    repo = shop["repo"]
    m = shop["manage"]
    before = repo.data["epoch"]
    repo.data["protection"] = {"test": True}
    try:
        assert action(m, "create", 409)["code"] == "RECONCILIATION_HOLD"
    finally:
        del repo.data["protection"]
    assert before == repo.data["epoch"]


def test_rehearsal_backup_and_drill(shop):
    repo = shop["repo"]
    with repo.env.freeze:
        record = repo.backup("manual", "trademanage")
        assert record["checks"]["trade"]["trade_order"] >= 100000
        repo.drill(record, "trademanage")
        assert record["drill"]["consistent"]


def test_frozen_ledger_and_rollback(tmp_path):
    with temporary() as owner:
        assert pg.migrate(owner)
        legacy = pg.dump(owner, tmp_path / "old")
        assert "trade" not in legacy
        with psycopg.connect(owner) as c:
            generate(c, 71, "2025-12-20", volume=1000)
        with psycopg.connect(owner) as c:
            assert c.execute("select count(*) from ship_trade.trade_order").fetchone() == (1000,)
            with pytest.raises(RuntimeError, match="TRADE_SCHEMA_DRIFT"), c.transaction():
                c.execute("alter table ship_trade.trade_line add column invalid text")
                trade_schema.check(c)
            with pytest.raises(RuntimeError, match="TRADE_RECONCILE"), c.transaction():
                c.execute("update ship_trade.trade_order set cents=cents+1 where id=1")
                trade_schema.reconcile(c)
        current = pg.dump(owner, tmp_path / "new")
        assert current["trade"]["trade_case"] == 100
    with temporary() as dest:
        pg.migrate(dest)
        assert pg.restore(dest, tmp_path / "old") == legacy
        filename = tmp_path / "new/trade_case.bin"
        binary = filename.read_bytes()
        filename.write_bytes(binary[:-1])
        with pytest.raises(RuntimeError):
            pg.restore(dest, tmp_path / "new")
        with psycopg.connect(dest) as c:
            assert not trade_schema.exists(c)
        filename.write_bytes(binary)
        assert pg.restore(dest, tmp_path / "new") == current
        with pytest.raises(RuntimeError):
            pg.restore(dest, tmp_path / "new")


@pytest.mark.parametrize(
    "seed,day",
    [
        (0, "2025-01-01"),
        (True, "2025-01-01"),
        (1000000, "2025-01-01"),
        ("771", "2025-01-01"),
        (77, "2026-02-29"),
        (77, "2099-01-01"),
        (77, "2019-12-31"),
        (77, "01.01.2025"),
    ],
)
def test_batch_rejects_bad_parameters(seed, day):
    from core.common import Problem

    with pytest.raises(Problem, match="ORDER_FIELDS"):
        generate(None, seed, day)


def test_deterministic_generation():
    with temporary() as owner, psycopg.connect(owner) as c:

        def compare(seed):
            generate(c, seed, "2025-12-31", 1000)
            lines = c.execute("""select o.id,shop,buyer,ordered,cents,state,sku,quantity,batch
                    from ship_trade.trade_order o join ship_trade.trade_line on o.id=oid order by o.id,sku""").fetchall()
            c.rollback()
            return lines

        first = compare(190)
        assert compare(190) == first
        assert compare(191) != first
        assert not trade_schema.exists(c)


def test_order_change_control_rollback(shop, monkeypatch):
    from core.common import Problem

    m = shop["manage"]
    repo = shop["repo"]
    before = get(m, "summary")

    def reject():
        raise Problem(409, "PENDING_CHANGE")

    monkeypatch.setattr(repo, "change", reject)
    args = dict(shop=3, buyer=22, lines=[dict(sku=1, quantity=1)])
    assert action(m, "create", 409, **args)["code"] == "PENDING_CHANGE"
    after = get(m, "summary")
    assert before["orders"] == after["orders"] and before["audit"] == after["audit"]


def test_conflicting_operators(shop):
    from concurrent.futures import ThreadPoolExecutor

    m = shop["manage"]
    obj = action(m, "create", shop=4, buyer=30000, lines=[dict(sku=101, quantity=2)])
    payload = dict(oid=obj["oid"], revision=1, action="dispatch")

    def send(client):
        cmd = str(uuid4())
        return client.post(
            "/orders/actions", headers={"Idempotency-Key": cmd}, json=dict(command_id=cmd, **payload)
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(send, [shop["shipping"], m]))
    assert sorted(results) == [200, 409]
    d = detail(m, obj["oid"])
    assert d["revision"] == 2 and d["state"] == "SHIPPED" and len(d["events"]) == 2


def test_partial_refund_accounting(shop):
    m = shop["manage"]
    oid = action(m, "create", shop=5, buyer=12, lines=[dict(sku=3, quantity=1)])["oid"]
    action(m, "dispatch", oid=oid, revision=1)
    action(m, "sign", oid=oid, revision=2)
    total = detail(m, oid)["cents"]
    one = action(m, "claim", oid=oid, revision=3, scenario="PARTIAL", cents=1)
    action(m, "claim", oid=oid, revision=4, scenario="PARTIAL", cents=total - 1)
    action(m, "review", oid=oid, revision=5, cid=one["cid"])
    action(m, "claim", 409, oid=oid, revision=6, scenario="ONLY", cents=1)
    info = detail(m, oid)
    assert info["remaining"] == 0 and len(info["cases"]) == 2
    assert all(row["net"] is None for row in info["cases"])


def test_reopen_keeps_seed_ledger(tmp_path):
    from pilot.trade_read import detail

    home = tmp_path / "home"
    with locked(home):
        with Repository(home).live() as env:
            with env.freeze, psycopg.connect(env.owner) as c:
                generate(c, 882, "2026-03-31", 1000)
                env.repo.change()
                first = detail(c, 1, True, True)
        with Repository(home).live() as env:
            with psycopg.connect(env.owner) as c:
                c.execute("set local search_path=ship_trade,pg_catalog")
                assert detail(c, 1, True, True) == first
                assert c.execute("select count(*) from trade_order").fetchone() == (1000,)

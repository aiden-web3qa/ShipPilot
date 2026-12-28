"""Run with python -m pytest -q tests/p2_relations.py. Temporary PG and synthetic data only."""

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest

from core.common import Problem
from core.db import ROOT, isolated
from lab.cluster import temporary
from lab.runtime import laboratory
from phase2 import relations as rel
from phase2.relations_logic import normalize, score, token


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    with temporary() as owner, laboratory(owner, tmp_path_factory.mktemp("p2-graph")) as kit:
        with psycopg.connect(owner) as c:
            c.execute((ROOT / "db/pg/p2_relations.sql").read_text("utf8"))
        yield kit.dsns["api"]


@pytest.fixture
def graph(demo, request):
    with isolated(demo, "DEMO", "ship_api") as c:
        yield c, ("DEMO", "SHOP-A", request.node.name)


def evidence(tag, data):
    folder = os.getenv("P2_REPORT") or os.getenv("P2_REPORT_DIR")
    if folder:
        output = Path(folder) / "relations"
        output.mkdir(exist_ok=True, parents=True)
        (output / (tag + ".json")).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", "utf8")


def test_T14_01_shared_node_and_privacy(graph):
    args: tuple[str, str, str]
    c, args = graph
    result = rel.query(c, *args)
    assert not result["truncated"] and result["metrics"]["component_size"] == 2
    assert result["metrics"]["address_accounts"] == 2
    assert result["metrics"]["ratio"] == dict(numerator=2, denominator=3, value=2 / 3)
    assert result["metrics"]["device_accounts"] is None
    assert result["g01"]["points"] == 0
    raw = json.dumps(result, ensure_ascii=False)
    assert not any(
        k in raw for k in ["演练路", "601室", "13600000001", args[2], "SHOP-A", "digest", "token"]
    )
    public = next(n for n in result["nodes"] if n["public"])
    assert len([e for e in result["edges"] if e["target"] == public["id"]]) == 1
    assert (
        c.execute("select count(*) n from p2_rel_event where dataset=%s and slot=3", (args[2],)).fetchone()[
            "n"
        ]
        >= 500
    )
    evidence("T14-01", result)


def test_T14_02_address_domains():
    for x in ("3栋2单元", "3-2", "东区3栋2单元601室", "模拟市测试区演练路8号3栋2单元"):
        assert normalize("address", x) is None
    full = "模拟市测试区演练路8号3栋2单元601室"
    assert normalize("address", full) == normalize(
        "address", " 模拟市 测试区 演练路８号 ３栋２单元６０１室 "
    )
    assert not normalize("phone", "136****0001")
    assert not normalize("device", "SIM-1") and not normalize("ip", "192.0.2.1")
    assert token("T1", "S", "address", full, 1) != token("T2", "S", "address", full, 1)
    assert token("T1", "S", "address", full, 1) != token("T1", "S", "address", full, 2)
    assert token("T1", "S", "address", full, 1) != token("T1", "S", "phone", full, 1)
    evidence(
        "T14-02",
        dict(
            ambiguous_rejected=True,
            masked_rejected=True,
            tenant_domains_separate=True,
            default_device_and_ip=False,
        ),
    )


def test_T14_03_budget_rotation_and_replay(graph):
    args: tuple[str, str, str]
    c, args = graph
    t = datetime.now(UTC)
    old = rel.query(c, *args, as_of=t)
    timed = rel.query(c, *args, budget_ms=0)
    assert timed["truncated"] and timed["reason"] == "TIMEOUT" and not timed["g01"]["eligible"]
    assert timed["metrics"]["ratio"]["value"] is None
    assert rel.query(c, *args, node_limit=2)["reason"] == "NODE_LIMIT"
    assert rel.query(c, *args, edge_limit=1)["reason"] == "EDGE_LIMIT"
    rel.rotate(c, *args)
    rows = c.execute(
        "select key_id,count(*) n from p2_rel_alias where dataset=%s group by key_id", (args[2],)
    ).fetchall()
    assert len(rows) == 2
    new = rel.query(c, *args, as_of=t)
    assert new["metrics"] == old["metrics"] and len(new["edges"]) == len(old["edges"])
    assert new["generation"] > old["generation"]
    rel.retire(c, *args)
    assert (
        c.execute(
            "select count(distinct key_id) n from p2_rel_alias where dataset=%s", (args[2],)
        ).fetchone()["n"]
        == 1
    )
    assert rel.query(c, *args, as_of=t)["metrics"] == old["metrics"]
    evidence(
        "T14-03",
        dict(
            before=old["metrics"],
            after=new["metrics"],
            fallback=timed["reason"],
            generations=[old["generation"], new["generation"]],
        ),
    )


def test_T14_04_asof_and_cancellation(graph):
    args: tuple[str, str, str]
    c, args = graph
    thursday = datetime(2026, 11, 19, 12, tzinfo=UTC)
    rel.query(c, *args)
    c.execute("delete from p2_rel_event where dataset=%s", (args[2],))

    def event(seq, account, kind, occurred, known, order, revoked=None, ref="external"):
        c.execute(
            "insert into p2_rel_event values(%s,%s,%s,%s,1,%s,%s,%s,%s,%s,%s,%s)",
            (
                *args,
                seq,
                account,
                order,
                kind,
                thursday + timedelta(days=occurred),
                thursday + timedelta(days=known),
                None if revoked is None else thursday + timedelta(days=revoked),
                ref,
            ),
        )

    event(1, 0, "signed", -3, -3, 101)
    event(2, 1, "signed", -3, -3, 102)
    event(3, 1, "claim", -1, 1, 102)
    event(4, 1, "claim", -1, 1, 102)
    event(5, 2, "claim", -7, -7, 103)
    event(6, 3, "claim", 0, 0, 104, 1)
    event(7, 4, "claim", -1, -1, 105, ref=args[2])
    before = rel.query(c, *args, as_of=thursday)["metrics"]
    after = rel.query(c, *args, as_of=thursday + timedelta(days=2))["metrics"]
    assert before["ratio"]["numerator"] == 0 and before["address_accounts"] == 1
    assert after["address_accounts"] == 1 and after["ratio"]["value"] == 0.5
    assert rel.query(c, *args, as_of=thursday + timedelta(days=12))["metrics"]["ratio"]["value"] is None
    evidence("T14-04", dict(thursday=before, saturday=after))


def test_T14_05_independence(graph):
    args: tuple[str, str, str]
    c, args = graph
    view = rel.query(c, *args)
    assert not view["g01"]["eligible"]
    same = [("address", "form"), ("phone", "form")]
    different = [("address", "form"), ("phone", "source2")]
    assert not score(same, True, False)["eligible"] and not score(different, False, False)["eligible"]
    assert not score(different, True, True)["eligible"] and score(different, True, False)["eligible"]
    assert score(different * 2, True, False)["points"] == 0
    rel.rotate(c, *args)
    replay = rel.query(c, *args)
    assert replay["g01"]["points"] == 0 and replay["metrics"] == view["metrics"]
    evidence(
        "T14-05",
        dict(
            g01=view["g01"], rotated=replay["g01"], independent_preview_only=score(different, True, False)
        ),
    )


def test_relation_corrections_permissions_and_epochs(graph):
    args: tuple[str, str, str]
    c, args = graph
    result = rel.query(c, *args)
    node = next(n["id"] for n in result["nodes"] if n["kind"] == "phone")
    with pytest.raises(Problem):
        rel.correct(c, *args, node, "PUBLIC", " ")
    with pytest.raises(Problem):
        rel.correct(c, *args, node, "OTHER", "核实")
    corrected = rel.correct(c, *args, node, "WRONG", "内部纠错请勿外发")
    assert corrected["generation"] > result["generation"]
    assert corrected["history"][-1]["action"] == "WRONG"
    assert "内部纠错" not in str(corrected)
    assert not any(n["kind"] == "phone" for n in corrected["nodes"])
    with pytest.raises(Problem):
        rel.correct(c, *args, node, "WRONG", "旧版本")
    nid = next(n["id"] for n in corrected["nodes"] if n["kind"] == "address" and not n["public"])
    updated = rel.correct(c, *args, nid, "PUBLIC", "核实为代收点")
    assert updated["metrics"]["component_size"] == 1
    assert updated["metrics"]["ratio"]["value"] is None
    rel.withdraw(c, *args, "address")
    assert (
        c.execute(
            "select count(*) n from p2_rel_alias where dataset=%s and slot in (1,3)", (args[2],)
        ).fetchone()["n"]
        == 0
    )
    redacted = rel.nightly(c, *args)
    assert not any(n["kind"] == "address" for n in redacted["nodes"])
    with pytest.raises(Problem):
        rel.query(c, "T2", "SHOP-A", args[2])
    sibling = rel.query(c, "DEMO", "SHOP-B", args[2])
    assert sibling["metrics"]["component_size"] == 2 and not sibling["history"]
    evidence(
        "corrections",
        dict(
            original=result["metrics"],
            public=updated["metrics"],
            withdrawn=redacted["metrics"],
            history=redacted["history"],
        ),
    )


def test_graph_lock_deadline_preserves_parent_transaction(demo):
    args = ("DEMO", "SHOP-A", "busy")
    with isolated(demo, "DEMO", "ship_api") as c:
        rel.query(c, *args)
    with isolated(demo, "DEMO", "ship_api") as blocking, isolated(demo, "DEMO", "ship_api") as c:
        blocking.execute("select * from p2_rel_scope where dataset='busy' for update")
        prior = c.execute("show statement_timeout").fetchone()
        degraded = rel.query(c, *args, budget_ms=40)
        assert degraded["truncated"] and degraded["reason"] == "TIMEOUT"
        assert c.execute("show statement_timeout").fetchone() == prior
        assert not degraded["edges"] and not degraded["g01"]["eligible"]
        evidence("lock", degraded)
    with isolated(demo, "T2", "ship_api") as c:
        assert not c.execute("select 1 from p2_rel_scope where dataset='busy'").fetchone()
        t2 = rel.query(c, "T2", *args[1:])
        assert len(t2["nodes"]) == 5 and t2["generation"] == 1
    with isolated(demo, "DEMO", "ship_api") as c:
        normal = rel.query(c, *args)
        assert not normal["truncated"] and normal["nodes"][1]["id"] != t2["nodes"][1]["id"]


def test_replay_after_key_change_and_field_revocation(graph):
    args: tuple[str, str, str]
    c, args = graph
    rel.rotate(c, *args)
    res = rel.nightly(c, *args)
    t = datetime.now(UTC) - timedelta(hours=5)
    ev = dict(
        event_id=902,
        account=2,
        order=13,
        event_kind="claim",
        happened_at=t,
        kind="address",
        source="form",
        value="模拟市测试区演练路8号３栋２单元601室",
        source_case="SIM-INCOMING",
    )
    assert not rel.observe(c, *args, **dict(ev, kind="ip", source="device", value="192.0.2.1"))
    assert not rel.observe(c, *args, **dict(ev, value="3-2"))
    assert not rel.observe(c, *args, **dict(ev, source_case=args[2]))
    assert rel.observe(c, *args, **ev)
    assert not rel.observe(c, *args, **ev)
    with pytest.raises(Problem, match="EVENT_REUSED"):
        rel.observe(c, *args, **dict(ev, order=91))
    assert not c.execute("select 1 from p2_rel_checkpoint where dataset=%s", (args[2],)).fetchone()
    updated = rel.query(c, *args)
    assert updated["generation"] == res["generation"] + 1
    assert updated["metrics"]["address_accounts"] == 3
    assert rel.retire(c, *args)["metrics"] == updated["metrics"]
    assert rel.cancel(c, *args, 902)["metrics"] == res["metrics"]
    assert not rel.observe(c, *args, **ev)
    rel.withdraw(c, *args, "address")
    assert not rel.observe(c, *args, **dict(ev, event_id=903))
    assert not c.execute("select 1 from p2_rel_event where dataset=%s and slot=1", (args[2],)).fetchone()
    evidence("replay", dict(before=res["metrics"], after=updated["metrics"], revoked=True))


def test_batch_hint_and_deterministic_replay(graph):
    args: tuple[str, str, str]
    c, args = graph
    view = rel.query(c, *args)
    n = next(x for x in view["nodes"] if x["kind"] == "address" and not x["public"])
    changed = rel.correct(c, *args, n["id"], "BATCH", "复核冷链")
    assert "同批损耗已登记" in changed["batch"] and not changed["g01"]["points"]
    for _ in range(13):
        rel.retire(c, *args)
    assert "同批损耗已登记" in rel.query(c, *args)["batch"]
    assert "已登记" not in rel.query(c, *args, as_of=datetime.fromisoformat(view["as_of"]))["batch"]


def test_effective_time_cutoffs_and_reordered_cancellation(graph):
    args: tuple[str, str, str]
    c, args = graph
    tenant, shop, rid = args
    start = rel.query(c, *args)
    event = dict(
        event_id=944,
        account=17,
        order=99,
        event_kind="claim",
        happened_at=datetime.now(UTC) - timedelta(hours=6),
        kind="address",
        source="form",
        value="模拟市测试区演练路8号３栋２单元601室",
        source_case="SIM-LATE",
    )
    assert rel.observe(c, *args, **event)
    mid = rel.query(c, *args)
    assert mid["metrics"]["address_accounts"] == 3
    assert rel.observe(c, *args, **dict(event, kind="phone", value="13600000001"))
    assert rel.query(c, *args)["metrics"]["component_size"] == 3
    end = rel.cancel(c, tenant, shop, rid, 944)
    assert end["metrics"] == start["metrics"]
    assert rel.cancel(c, tenant, shop, rid, 944)["generation"] == end["generation"]
    for snapshot in (start, mid, end):
        replay = rel.query(c, *args, as_of=datetime.fromisoformat(snapshot["as_of"]))
        assert replay["metrics"] == snapshot["metrics"] and replay["history"] == snapshot["history"]
    times = c.execute(
        "select visible_at, invalidated_at from p2_rel_event where dataset=%s and event_id=944 and slot=1",
        (rid,),
    ).fetchone()
    assert rel.query(c, *args, as_of=times["visible_at"])["metrics"] == start["metrics"]
    assert rel.query(c, *args, as_of=times["invalidated_at"])["metrics"] == mid["metrics"]
    rel.cancel(c, tenant, shop, rid, 945)
    rel.rotate(c, *args)
    rel.retire(c, *args)
    assert not rel.observe(c, *args, **event)
    assert not rel.observe(c, *args, **dict(event, event_id=945))
    assert rel.query(c, *args)["metrics"] == start["metrics"]
    evidence("event-order", dict(before=start["metrics"], during=mid["metrics"], after=end["metrics"]))


def test_historical_correction_and_irrevocable_field_removal(graph):
    args: tuple[str, str, str]
    c, args = graph
    tenant, shop, rid = args
    initial = rel.query(c, *args)
    at = datetime.fromisoformat(initial["as_of"])
    phone = next(node["id"] for node in initial["nodes"] if node["kind"] == "phone")
    corrected = rel.correct(c, tenant, shop, rid, phone, "WRONG", "关联归属有误")
    assert not any(n["kind"] == "phone" for n in corrected["nodes"])
    replay = rel.query(c, *args, as_of=at)
    assert any(n["kind"] == "phone" for n in replay["nodes"])
    assert replay["history"] == initial["history"]
    rel.withdraw(c, tenant, shop, rid, "phone")
    rel.rotate(c, *args)
    assert not any(n["kind"] == "phone" for n in rel.query(c, *args, as_of=at)["nodes"])

"""Run explicitly: python -m pytest -q tests/p2_vision.py."""

import json
import os
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from math import sqrt
from pathlib import Path
from time import perf_counter

import psycopg
import pytest

from core.common import Problem, now
from core.db import ROOT, isolated
from lab.cluster import temporary
from lab.runtime import laboratory
from phase2 import vision as v


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    with temporary() as owner, laboratory(owner, tmp_path_factory.mktemp("visual")) as env:
        with psycopg.connect(owner, autocommit=True) as c:
            exists = c.execute("select to_regclass('ship_p1.p2_vector')").fetchone()
            if not exists or not exists[0]:
                c.execute((ROOT / "db/pg/p2_vision.sql").read_text("utf8"))
        yield env.dsns["api"]


def record(name, report):
    if root := os.getenv("P2_REPORT"):
        d = Path(root)
        d.mkdir(exist_ok=True, parents=True)
        (d / (name + ".json")).write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf8")


def test_T13_01_background():
    reference = v.photo(1)
    other = v.photo(1, other=True)

    def similarity(mode):
        x, y = [v.encode(v.decode(raw), v.BOX, mode) for raw in (reference, other)]
        return v.cosine(x, y)

    assert similarity("whole") > similarity("crop") + 0.05
    assert len(v.encode(v.decode(reference), v.BOX)) == 512
    report = v.strata()
    assert len(report) == 9 and all(row["n"] >= 6 for row in report)
    record("vision-strata", report)


def test_T13_02_independent_reasons():
    items = v.synthetic_rows("DEMO", "SHOP-A", "case1")
    rows = [
        dict(row, quality="遮挡" if row["kind"] == "shipment" else None)
        for row in items
        if row["sample_id"] != "B3"
    ]
    result = v.compare(rows, "case1", "other", now(), v.SPACE)
    assert result["shipment"]["score"] is None and "遮挡" in result["shipment"]["reason"]
    assert result["batch"]["score"] is None and "不足" in result["batch"]["reason"]
    partial = v.compare(items[:-1], "case1", "other", now(), v.SPACE)
    assert partial["shipment"]["score"] is not None and partial["batch"]["score"] is None


def test_T13_03_scoped_exact(source):
    raw = v.demo_photo()
    with isolated(source, "DEMO", "ship_api") as c:
        base = v.analyze(c, "DEMO", "SHOP-A", "one", raw, 1)
        other = v.analyze(c, "DEMO", "SHOP-B", "one", raw, 1)
        assert other["batch"]["count"] == 3
        assert base["shipment"]["count"] == 3 and base["batch"]["count"] == 3
        assert [i["kind"] for i in base["images"]] == ["return", "shipment", "batch"]
        assert "embedding" not in json.dumps(base)
        assert v.visible(c, "DEMO", "SHOP-A", "one", base) == base
        with pytest.raises(Problem):
            v.visible(c, "DEMO", "SHOP-B", "one", base)
        assert v.withdraw(c, "DEMO", "SHOP-B", "one", "B1")["withdrawn"]
        assert v.visible(c, "DEMO", "SHOP-A", "one", base) == base
        rows = c.execute(
            "select embedding from p2_vector where tenant_id='DEMO' and shop_id='SHOP-A'"
        ).fetchall()
        assert len(rows) == 7 and all(len(row["embedding"]) == 512 for row in rows)
        assert v.cosine(rows[0]["embedding"], rows[0]["embedding"]) == pytest.approx(1, abs=1e-5)
    with isolated(source, "T2", "ship_api") as c:
        assert not c.execute("select 1 from p2_vector").fetchone()
        other = v.analyze(c, "T2", "SHOP-A", "one", raw, 1)
        assert other["comparison_id"] != base["comparison_id"] and other["batch"]["count"] == 3
        with pytest.raises(Problem):
            v.visible(c, "T2", "SHOP-A", "one", base)


def test_T13_04_duplicate_self():
    rows = v.synthetic_rows("DEMO", "SHOP-A", "x")
    sample = next(row for row in rows if row["sample_id"] == "B1")
    repeat = [dict(sample, asset_sha=f"angle{i}") for i in range(10)]
    repeat.extend(
        [
            dict(sample, sample_id="B4", asset_sha="self"),
            dict(sample, sample_id="B5", source_return="x", asset_sha="other-angle"),
        ]
    )
    r = v.compare(repeat, "x", "self", now(), v.SPACE)
    assert r["batch"]["count"] == 1 and r["batch"]["score"] is None and len(r["excluded"]) == 2
    assert r["batch"]["samples"][0]["views"] == 10


def test_T13_05_no_mixed_spaces():
    rows = v.synthetic_rows("DEMO", "SHOP-A", "case2")
    new = [dict(a, space_id="new") for a in rows if a["sample_id"] in ("B1", "B2")]
    rows += new
    prior = v.compare(rows, "case2", "self", now(), v.SPACE)
    partial = v.compare(rows, "case2", "self", now(), "new")
    assert prior["batch"]["count"] == 3 and prior["batch"]["score"] is not None
    assert partial["batch"]["count"] == 2 and partial["batch"]["score"] is None
    assert partial["shipment"]["count"] == 0 and partial["shipment"]["score"] is None


def test_T13_example_and_bad_vectors():
    rows = v.synthetic_rows("DEMO", "SHOP-A", "example")
    for row, cos in zip(rows, [0.54, 0.60, 0.66, 0.70, 0.76, 0.82], strict=True):
        row["cosine"] = v.cosine([1, 0] + [0] * 510, [cos, sqrt(1 - cos * cos)] + [0] * 510)
    both = v.compare(rows, "example", "self", now(), v.SPACE)
    assert both["shipment"]["cosine"] == 0.60 and both["shipment"]["score"] == 0.80
    assert both["batch"]["cosine"] == 0.76 and both["batch"]["score"] == 0.88
    for invalid in ([0] * 512, [1] * 511, [float("inf")] * 512, [float("nan")] * 512):
        with pytest.raises(Problem):
            v.normalize(invalid)
    record("vision-example", both)


def test_T13_exclusions_and_priority():
    rows = v.synthetic_rows("DEMO", "SHOP-A", "X")
    best = dict(rows[0], quality_rank=-1.0, asset_sha="fourth", sample_id="S4", cosine=1.0)
    entries = (
        [best]
        + rows
        + [
            dict(rows[-1], sample_id="B4", asset_sha="future", available_at=now() + timedelta(days=1)),
            dict(rows[-1], sample_id="B5", asset_sha="box", packaging="CLOSED"),
            dict(rows[-1], sample_id="B6", asset_sha="other-sku", sku="other"),
        ]
    )
    result = v.compare(entries, "X", "self", now(), v.SPACE)
    assert result["batch"]["count"] == result["shipment"]["count"] == 3 and len(result["excluded"]) == 4
    assert "S4" not in [s["sample_id"] for s in result["shipment"]["samples"]]


def test_T13_revoke_and_history(source):
    with isolated(source, "DEMO", "ship_api") as c:
        old = v.analyze(c, "DEMO", "SHOP-A", "v1", v.demo_photo(), 1)
        with pytest.raises(Problem):
            v.withdraw(c, "DEMO", "SHOP-A", "v1", "non-existent")
        assert v.withdraw(c, "DEMO", "SHOP-A", "v1", "B2")["withdrawn"]
        assert v.withdraw(c, "DEMO", "SHOP-A", "v1", "B2")["withdrawn"]
        unavailable = v.visible(c, "DEMO", "SHOP-A", "v1", old)
        assert unavailable["withdrawn"] and unavailable["batch"]["score"] is None
        assert not any(x["kind"] == "batch" for x in unavailable["images"])
        assert unavailable["shipment"] == old["shipment"]
        current = v.analyze(c, "DEMO", "SHOP-A", "v1", v.demo_photo(), 2)
        assert current["batch"]["count"] == 2 and current["batch"]["score"] is None
        assert current["comparison_id"] != old["comparison_id"]


def test_T13_no_region_and_weak_images(source):
    with isolated(source, "DEMO", "ship_api") as c:
        blank = v.flat_photo()
        for raw, box in [(blank, v.BOX), (v.photo(13), None)]:
            res = v.analyze(c, "DEMO", "SHOP-A", "z", raw, 2, box)
            assert res["shipment"]["score"] is res["batch"]["score"] is None
        with pytest.raises(Problem):
            v.analyze(c, "DEMO", "SHOP-A", "z", b"not-a-jpeg", 2)
        with pytest.raises(Problem):
            v.analyze(c, "DEMO", "SHOP-A", "z", v.photo(9), 2, [-1, 0, 1, 1])


def test_T13_scan_profile(source):
    raw = v.demo_photo()

    def request(n):
        start = perf_counter()
        with isolated(source, "T2", "ship_api") as c:
            out = v.analyze(c, "T2", "SHOP-A", "repeat", raw, n + 1)
        assert out["shipment"]["count"] == 3 and out["batch"]["count"] == 3
        return dict(
            elapsed_ms=round((perf_counter() - start) * 1000, 3),
            scan_ms=out["scan_ms"],
            backend=out["backend"],
            score=out["batch"]["score"],
            candidates=out["candidates"],
        )

    tracemalloc.start()
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            observed = list(pool.map(request, range(10)))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert len({r["score"] for r in observed}) == 1
    record(
        "vision",
        dict(
            concurrency=2,
            python_peak_bytes=peak,
            samples=observed,
            p95_ms=max(row["elapsed_ms"] for row in observed),
        ),
    )


def test_T13_sql_space_gate(source):
    with isolated(source, "DEMO", "ship_api") as c:
        v.analyze(c, "DEMO", "SHOP-A", "space-test", v.demo_photo(), 1)
        fixtures = v.synthetic_rows("DEMO", "SHOP-A", "space-test")
        for x in fixtures[::2]:
            v._insert(c, dict(x, space_id="candidate"))
        partial = v.coverage(c, "DEMO", "SHOP-A", "space-test", "candidate")
        assert (
            partial["required"] >= 5
            and partial["covered"] < partial["required"]
            and not partial["eligible_for_review"]
        )
        assert partial["active_space"] == v.SPACE
        for x in fixtures[1::2]:
            v._insert(c, dict(x, space_id="candidate"))
        full = v.coverage(c, "DEMO", "SHOP-A", "space-test", "candidate")
        assert (
            full["covered"] == full["required"]
            and full["eligible_for_review"]
            and full["active_space"] == v.SPACE
        )
        assert not v.coverage(c, "DEMO", "SHOP-B", "space-test", "candidate")["eligible_for_review"]
        record("vision-coverage", dict(partial=partial, full=full))


def test_T13_sql_dimension_and_real_upload(source):
    with isolated(source, "DEMO", "ship_api") as c:
        rows = v.synthetic_rows("DEMO", "SHOP-A", "shape-test")
        for candidate in [
            [0.0] * 512,
            [1.0] * 512,
            [float("nan")] * 512,
            [float("inf")] * 512,
            [0.1] * 511,
        ]:
            with pytest.raises(psycopg.errors.CheckViolation), c.transaction():
                v._insert(c, dict(rows[0], embedding=candidate))
        custom = v.analyze(c, "DEMO", "SHOP-A", "shape-test", v.photo(61), 1, box=v.BOX)
        assert custom["input_asset_sha"] == v.checksum(v.photo(61))
        assert all(x["kind"] != "return" for x in custom["images"])
        assert custom["shipment"]["score"] is not None
        replay = v.analyze(c, "DEMO", "SHOP-A", "shape-test", v.photo(61), 2, box=[0.2, 0.125, 0.80, 0.875])
        assert (
            replay["reference_digest"] == custom["reference_digest"]
            and replay["input_digest"] != custom["input_digest"]
        )
        assert not c.execute("select 1 from p2_comparison where snapshot ? 'images'").fetchone()


def test_T13_coverage_requires_same_source_version_and_roi(source):
    with isolated(source, "DEMO", "ship_api") as c:
        scope = ("DEMO", "AUDIT", "audit-1")
        v.analyze(c, *scope, v.demo_photo(), 1)
        rows = v.synthetic_rows(*scope)
        # Substituting a different attachment of this return must not increase the denominator.
        for name in (v.SPACE, "migrating"):
            v._insert(c, dict(rows[0], space_id=name, asset_sha=v.checksum(v.demo_photo())))
            v._insert(c, dict(rows[2], space_id=name, asset_sha="a" * 64, source_return=scope[2]))
        changes = [
            dict(meta=dict(rows[0]["meta"], version=2)),
            dict(meta=dict(rows[1]["meta"], box=[0, 0, 1, 1])),
            dict(roi_digest=v.digest([0, 0, 1, 1]), meta=dict(rows[2]["meta"], box=[0, 0, 1, 1])),
            dict(sku="another"),
            dict(packaging="CLOSED"),
            dict(batch_id="SIM-LOT-B"),
        ]
        for row, changeset in zip(rows, changes, strict=True):
            v._insert(c, dict(row, space_id="migrating", **changeset))
        result = v.coverage(c, *scope, "migrating")
        assert result["required"] == len(result["missing"]) == 6 and result["covered"] == 0
        assert not result["eligible_for_review"] and not result["exact"]["candidate"]
        assert not v.coverage(c, *scope, v.SPACE)["eligible_for_review"]
        assert not v.coverage(c, "DEMO", "AUDIT", "audit-2", "migrating")["eligible_for_review"]


def test_T13_exact_probe_stays_inside_each_space(source):
    with isolated(source, "DEMO", "ship_api") as c:
        scope = ("DEMO", "PROBE", "probe-1")
        v.analyze(c, *scope, v.demo_photo(), 1)
        for row in v.synthetic_rows(*scope):
            # A global sign change preserves in-space cosines but reverses cross-space scores.
            v._insert(c, dict(row, space_id="negated", embedding=[-x for x in row["embedding"]]))
        report = v.coverage(c, *scope, "negated")
        assert report["eligible_for_review"] and report["coverage"] == 1
        assert len(report["exact"]["candidate"]) == 5
        assert report["exact"]["candidate"] == report["exact"]["active"]
        assert report["active_space"] == v.SPACE
        v.withdraw(c, *scope, "B1")
        reduced = v.coverage(c, *scope, "negated")
        assert reduced["required"] == reduced["covered"] == 5
        assert "B1" not in {item["sample_id"] for item in reduced["exact"]["candidate"]}

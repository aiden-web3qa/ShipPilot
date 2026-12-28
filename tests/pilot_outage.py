"""H03/H08 virtual load, pre-approved shifts and independent sampler validation."""

import csv
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from core.common import utc
from edge.db import migrate
from ops.watch import observe
from pilot.backlog import DAY, SHIFT, WATCH, analyze_sample, staffing
from pilot.outage import BOOT, GB, MB, actor, eta_seconds, export, roster, run, simulate


def test_H03_H08_virtual_day_dual_station_and_order_balance(tmp_path):
    dest = Path(os.environ.get("PILOT_REPORT", str(tmp_path))) / "outage"
    ids = set()
    for station, volume in (("ST-03", 54), ("RC-02", 72)):
        report = export(dest, station, "NORMAL")
        assert report["passed"] and report["simulated"]
        metrics = report["metrics"]
        assert not metrics["field_approved"] and not metrics["network_verified"]
        assert metrics["outage_count"] == 1200 and metrics["outage_bytes"] == volume * GB
        assert metrics["opened"] == metrics["verified"] > 1200
        assert metrics["pending_bytes"] == metrics["awaiting"] == 0
        assert metrics["recovery_new"] == metrics["verified"] - 1200
        assert [r["opened"] for r in metrics["shifts"]] == [400] * 3
        assert [r["waiting"] for r in metrics["shifts"]] == [400, 800, 1200]
        assert abs(metrics["predicted_clear_s"] - metrics["first_empty_s"]) < 72
        assert sum(n["net_drain"] for n in metrics["recovery"]) == metrics["outage_bytes"]
        assert all(i["net_drain"] > 0 for i in metrics["recovery"])
        assert sum(n["bytes_sent"] for n in metrics["recovery"]) == metrics["uploaded_bytes"]
        assert (
            sum(n["added_bytes"] for n in metrics["recovery"])
            == metrics["recovery_new"] * metrics["duration_s"] * MB
        )
        assert 0 < metrics["min_free_bytes"] == metrics["initial_free_bytes"] - metrics["uploaded_bytes"]
        with (dest / f"{station}-NORMAL.csv").open(encoding="utf-8-sig", newline="") as f:
            sheets = list(csv.DictReader(f))
        assert len(sheets) == metrics["opened"]
        assert sum(int(row["segments"]) for row in sheets) == metrics["segment_count"]
        assert len({row["permit"] for row in sheets if row["phase"] == "OFFLINE"}) == 12
        for row in sheets:
            assert row["order"] == row["receipt"] and row["order"] not in ids
            assert row["status"] == "VERIFIED" and row["local_sha"] == row["receipt_sha"]
            assert int(row["verified_s"]) >= max(DAY, int(row["sealed_s"]))
            ids.add(row["order"])
    assert eta_seconds(54 * GB, 3 * MB, MB) == 27000
    assert eta_seconds(54 * GB, MB, MB) is None
    assert eta_seconds(54 * GB, MB, 2 * MB) is None


def test_H03_no_renewal_or_handover():
    station = "ST-03"
    gates = roster(station, "NORMAL", 7200)
    first = gates[0][1]
    assert not first.can_start(actor(station, 0), BOOT, 7200000)
    assert not gates[SHIFT][1].can_start(actor(station, 0), BOOT, SHIFT * 1000)
    assert not gates[SHIFT][1].can_start(actor(station, SHIFT), "another-boot", SHIFT * 1000)
    assert first.allowed("SEAL", actor(station, 0), BOOT, 7200001, active=True)
    for sc, n, units in [("NO_RENEWAL", 1, [100, 0, 0]), ("NO_HANDOVER", 8, [400, 0, 400])]:
        report, rows = simulate(station, sc)
        metrics = report["metrics"]
        assert not report["passed"] and metrics["simulated_permits"] == n
        assert [r["opened"] for r in metrics["shifts"]] == units
        assert metrics["blocked"]["NO_TICKET"] == 1200 - sum(units)
        assert all(r["bytes"] == 0 for r in rows if r["status"] == "NO_TICKET")
        assert metrics["verified"] == metrics["opened"] > metrics["outage_count"]
        assert metrics["recommended_per_hour"] == 0


def test_H03_low_disk_does_not_recycle_or_oversubscribe():
    report, rows = simulate("ST-03", "NORMAL", {"free_gb": 40})
    m = report["metrics"]
    assert not m["h03_passed"] and not report["passed"]
    assert m["alerts"].keys() == {"CLEAR_PREVIEW", "REQUEST_RELEASE", "STOP"}
    assert 0 < m["outage_count"] < 1200
    assert m["blocked"]["NO_SPACE"] > 0
    assert m["min_free_bytes"] > m["longest_bytes"] + m["reserve_bytes"]
    assert sum(r["bytes"] for r in rows) == m["initial_free_bytes"] - m["min_free_bytes"]
    assert not run("ST-03", "LOW_DISK")["passed"]
    fast = run("RC-02", "NORMAL", {"orders_per_hour": 120})
    assert not fast["passed"] and fast["metrics"]["blocked"]["STATION_BUSY"] > 0


def test_H03_slow_link_or_misbinding_preserves_backlog(tmp_path):
    report = run("RC-02", "SLOW_UPLINK")
    m = report["metrics"]
    assert not report["passed"] and m["net_bytes_s"] < 0
    assert m["predicted_clear_s"] is m["first_empty_s"] is None
    assert m["recovery_new"] == 600
    assert m["pending_bytes"] > m["outage_bytes"]
    bad, rows = simulate("ST-03", "WRONG_RECEIPT")
    m = bad["metrics"]
    assert not bad["passed"] and m["pending_bytes"] == 90 * MB
    assert m["quarantined"] == ["ST-03-00001", "ST-03-00002"]
    assert m["first_empty_s"] is None
    assert sum(1 for r in rows if r["local_sha"] != r["receipt_sha"]) == 2
    assert sorted(r["order"] for r in rows) == sorted(r["receipt"] for r in rows)
    assert m["opened"] == m["verified"] + m["awaiting"] + len(m["quarantined"])
    dest = Path(os.environ.get("PILOT_REPORT", str(tmp_path))) / "outage"
    results = {
        sc: run("ST-03", sc)
        for sc in ("NO_RENEWAL", "NO_HANDOVER", "LOW_DISK", "SLOW_UPLINK", "UNDERSTAFFED", "WRONG_RECEIPT")
    }
    assert not any(v["passed"] for v in results.values())
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "faults.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), "utf8")


def test_H08_human_queue_carries_over():
    result = run("RC-02", "UNDERSTAFFED")
    m = result["metrics"]
    assert m["h03_passed"] and not m["h08_passed"] and not result["passed"]
    assert m["recommended_per_hour"] == 30
    shifts = m["manual"]["shifts"]
    assert [x["carried"] for x in shifts] == [0, 160, 320]
    assert [x["completed"] for x in shifts] == [240] * 3
    assert [x["pending"] for x in shifts] == [160, 320, 480]
    assert shifts[-1]["oldest_s"] == 34560
    assert shifts[-1]["due_15m"] > 0 and shifts[-1]["overdue"] > 0
    zero = staffing(24, 0)
    assert zero["pending"] == 576 and not zero["ok"] and zero["shifts"][-1]["oldest_s"] == DAY
    assert staffing(7, 7)["ok"] and staffing(50, 51)["ok"]


def test_H03_untrusted_parameters_rejected():
    bad_inputs: list[Any] = [
        True,
        {"free_gb": True},
        {"orders_per_hour": 0},
        {"orders_per_hour": 50000},
        {"uplink_mbps": float("inf")},
        {"review_per_hour": -1},
        {"station": "RC-02"},
    ]
    for params in bad_inputs:
        with pytest.raises(ValueError):
            run("ST-03", "NORMAL", params)
    for st, s in [("fake", "NORMAL"), ("ST-03", "UNKNOWN")]:
        with pytest.raises(ValueError):
            run(st, s)


def test_H03_recommendation_respects_last_seal_and_upload():
    # At these rates the fluid estimate consumes the entire recovery horizon.
    # The last package is still being captured when the earlier uploads finish.
    for station, cases in (
        ("ST-03", [(18, 60), (21, 70), (24, 80)]),
        ("RC-02", [(18, 45), (20, 50), (22, 55), (24, 60)]),
    ):
        for mbps, limit in cases:
            options = dict(orders_per_hour=limit, uplink_mbps=mbps, free_gb=400, review_per_hour=120)
            report = run(station, "NORMAL", options)
            m = report["metrics"]
            assert not report["passed"] and m["awaiting"] == 1
            assert m["recommended_per_hour"] == limit - 1
            approved = run(**m["recommended_run"])
            assert approved["passed"] and approved["metrics"]["pending_bytes"] == 0
        # An earlier seal at a lower rate fits exactly, so keep the full rate.
        exact = 40 if station == "ST-03" else 30
        report = run(station, "NORMAL", dict(orders_per_hour=exact, uplink_mbps=12))
        assert report["passed"] and report["metrics"]["recommended_per_hour"] == exact


def test_H03_recommended_normal_run_and_disk_floor():
    st = "ST-03"
    # 70.2 GB plus a 5% floor on the simulated 200 GB disk.
    tight = run(st, "NORMAL", {"free_gb": 80})
    assert not tight["passed"]
    assert tight["metrics"]["planned_with_margin_bytes"] == 80_200_000_000
    assert run(st, "NORMAL", {"free_gb": 81})["passed"]
    for scenario, changes in (
        ("LOW_DISK", {}),
        ("NORMAL", {"review_per_hour": 0}),
        ("NO_HANDOVER", {}),
        ("WRONG_RECEIPT", {}),
    ):
        m = run(st, scenario, changes)["metrics"]
        assert m["recommended_per_hour"] == 0 and m["recommended_run"] is None
    for scenario, changes in (
        ("NORMAL", {"free_gb": 13}),
        ("NORMAL", {"uplink_mbps": 1, "review_per_hour": 1}),
        ("SLOW_UPLINK", {}),
        ("UNDERSTAFFED", {}),
    ):
        m = run(st, scenario, changes)["metrics"]
        trial = m["recommended_run"]
        assert trial["station"] == st and trial["scenario"] == "NORMAL"
        assert trial["options"] == m["plan"] | {"orders_per_hour": m["recommended_per_hour"]}
        assert run(**trial)["passed"]


def write_sample(path, ticks):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(WATCH)
        for i, t in enumerate(ticks):
            w.writerow(
                [utc(now + timedelta(seconds=t)), t, 1000000 - i * 100, 1 + i, 1, utc(now), 100, i * 100]
            )


def test_H03_real_watch_format_and_discontinuities(tmp_path):
    db = tmp_path / "edge.sqlite"
    sample = tmp_path / "watch.csv"
    migrate(db)
    observe(db, sample, single=True)
    one = analyze_sample(sample)
    assert one["elapsed_s"] == 0
    assert one["samples"] == 1 and not one["continuous_24h"] and not one["network_verified"]
    ticks = list(range(0, DAY + 1, 60))
    write_sample(sample, ticks)
    report = analyze_sample(sample)
    assert report["continuous_24h"] and report["samples"] == 1441 and report["max_gap_s"] == 60
    assert report["average_drain_bytes_s"] == 0 and not report["field_approved"]
    # A missing first record may still have a final elapsed value of 86400.
    write_sample(sample, ticks[1:])
    assert not analyze_sample(sample)["continuous_24h"]
    write_sample(sample, ticks[:2] + ticks[3:])
    result = analyze_sample(sample)
    assert not result["continuous_24h"] and result["max_gap_s"] == 120
    assert result["average_drain_bytes_s"] is None
    for seq in ([0, 60, 60], [10, 9], [], [DAY + 1, DAY]):
        write_sample(sample, seq)
        with pytest.raises(ValueError):
            analyze_sample(sample)
    sample.write_text("not-a-sample\n", "utf8")
    with pytest.raises(ValueError):
        analyze_sample(sample)

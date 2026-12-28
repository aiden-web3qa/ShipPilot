"""Acceptance tests for the H03 simulator, with replayable evidence when ENDURANCE_REPORT is set."""

import csv
import json
import os
import shutil
import sys
from collections import Counter
from hashlib import sha256
from pathlib import Path

import pytest

from pilot.endurance_model import (
    DAY,
    DEFAULT,
    DURATION,
    GB,
    MB,
    RECOVERY_LIMIT,
    SCENARIOS,
    export,
    main,
    run,
    verify,
)


def read_trace(folder, name, metrics):
    path = folder / f"{name}.csv"
    assert sha256(path.read_bytes()).hexdigest() == metrics[f"{name}_sha256"]
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


@pytest.mark.parametrize("station", ["ST-03", "RC-02"])
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_endurance_station(tmp_path, station, scenario):
    folder = tmp_path / "evidence"
    report = export(folder, station, scenario, DEFAULT)
    assert verify(folder) == report
    assert report["simulated"] and not report["production_open"] and not report["field_signed"]
    assert report["station"] == station and report["scenario"] == scenario
    assert report["passed"] == (scenario in ("NORMAL", "FLAPPING")) == (not report["issues"])
    metrics = report["metrics"]
    assert metrics["offline_seconds"] == DAY == 86400 and not metrics["network_verified"]
    orders = read_trace(folder, "orders", metrics)
    samples = read_trace(folder, "samples", metrics)
    windows = read_trace(folder, "windows", metrics)
    size = DURATION[station] * MB
    accepted = [r for r in orders if r["sealed_s"]]
    assert len(accepted) == metrics["opened"] == metrics["outage_count"] + metrics["recovery_new"]
    assert len(orders) - len(accepted) == metrics["rejected"] == sum(metrics["blocked"].values())
    assert len({r["order"] for r in orders}) == len(orders)
    assert all(
        r["permit"] and int(r["sealed_s"]) - int(r["start_s"]) == DURATION[station] for r in accepted
    )
    assert all(int(r["receipt_s"]) >= max(DAY, int(r["sealed_s"])) for r in accepted if r["receipt_s"])
    verified = [r for r in accepted if r["status"] == "VERIFIED"]
    assert len(verified) == metrics["verified"]
    assert all(r["receipt"] == r["order"] and r["receipt_sha"] == r["local_sha"] for r in verified)
    assert metrics["awaiting"] * size == metrics["pending_bytes"] == (len(accepted) - len(verified)) * size
    assert sum(size - int(r["remaining"]) for r in accepted) == metrics["uploaded_bytes"]
    assert metrics["min_free_bytes"] == metrics["plan"]["free_gb"] * GB - len(accepted) * size
    assert len(samples) == metrics["sample_count"] == (DAY + metrics["recovery_seconds"]) // 60 + 1
    for i, sample in enumerate(samples):
        assert int(sample["time_s"]) == i * 60
        assert int(sample["pending_bytes"]) == (int(sample["sealed"]) - int(sample["verified"])) * size
        assert int(sample["uploaded_bytes"]) <= int(sample["available_bytes"])
        if i <= 1440:
            assert int(sample["uploaded_bytes"]) == int(sample["available_bytes"]) == 0
    assert int(samples[1440]["pending_bytes"]) == metrics["outage_bytes"]
    assert int(samples[-1]["pending_bytes"]) == metrics["pending_bytes"]
    assert len(metrics["shifts"]) == 3
    for shift in metrics["shifts"]:
        assert shift["opened"] + shift["rejected"] == 400
        assert shift["waiting"] == int(samples[shift["number"] * 480]["sealed"])
    assert [{k: int(v) for k, v in row.items()} for row in windows] == metrics["windows"]
    backlog = metrics["outage_bytes"]
    elapsed = 0
    for window in metrics["windows"]:
        assert 0 < window["elapsed_s"] <= 3600
        assert window["net_bytes"] == window["verified_bytes"] - window["added_bytes"]
        backlog -= window["net_bytes"]
        elapsed += window["elapsed_s"]
        assert backlog == window["pending_bytes"] == int(samples[1440 + elapsed // 60]["pending_bytes"])
    assert elapsed == metrics["recovery_seconds"]
    assert backlog == metrics["pending_bytes"]
    if report["passed"]:
        assert metrics["outage_count"] == 1200 and metrics["recovery_new"] > 0
        assert metrics["awaiting"] == metrics["rejected"] == 0
        assert 0 < metrics["first_empty_s"] <= elapsed <= RECOVERY_LIMIT
        assert all(w["net_bytes"] >= 0 for w in metrics["windows"])
        if scenario == "NORMAL":
            assert metrics["resumes"] == metrics["disconnects"] == 0
            assert int(samples[1455]["available_bytes"]) == 900 * 3 * MB
            assert int(samples[1470]["available_bytes"]) == 900 * (3 * MB + 2400000)
        else:
            assert metrics["resumes"] == metrics["disconnects"] == metrics["reconnects"] == 3
            assert sum(int(r["resumes"]) for r in accepted) == 3
            assert sum(w["link_down_s"] for w in metrics["windows"]) == 250
            assert samples[1441]["uploaded_bytes"] == samples[1442]["uploaded_bytes"] == str(21 * MB)
            assert int(accepted[0]["verified_s"]) == DAY + 120 + size // (3 * MB)
            assert metrics["uploaded_bytes"] == len(accepted) * size
    elif scenario == "WRONG_RECEIPT":
        assert "WRONG_RECEIPT" in report["issues"] and metrics["first_empty_s"] is None
        assert metrics["awaiting"] == len(metrics["quarantined"]) == 2
        assert Counter((r["receipt"], r["receipt_sha"]) for r in accepted) == Counter(
            (r["order"], r["local_sha"]) for r in accepted
        )
        assert all(r["status"] == "QUARANTINED" and not r["verified_s"] for r in accepted[:2])
        assert metrics["pending_bytes"] == 2 * size and metrics["uploaded_bytes"] == len(accepted) * size
    elif scenario == "SHIFT_GAP":
        assert metrics["blocked"] == {"NO_TICKET": 400}
        assert metrics["shifts"][1]["opened"] == 0 and metrics["shifts"][2]["opened"] == 400
        assert not any(r["shift"] == "2" for r in accepted)
    elif scenario == "LOW_DISK":
        assert not accepted and metrics["blocked"] == {"NO_SPACE": 1200}
        assert metrics["min_free_bytes"] == 2 * GB
        assert "INSUFFICIENT_RESERVE" in report["issues"]
    elif scenario == "SLOW_UPLINK":
        assert elapsed == RECOVERY_LIMIT and metrics["first_empty_s"] is None
        assert metrics["recovery_new"] == 600 and metrics["pending_bytes"] > metrics["outage_bytes"]
        assert "RECOVERY_TIMEOUT" in report["issues"]
        assert all(w["net_bytes"] < 0 for w in metrics["windows"])
    if output := os.environ.get("ENDURANCE_REPORT"):
        shutil.copytree(folder, Path(output) / "model" / station / scenario, dirs_exist_ok=True)


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"free_gb": 3},
        DEFAULT | {"free_gb": 1},
        DEFAULT | {"free_gb": 1001},
        DEFAULT | {"uplink_mbps": True},
        DEFAULT | {"orders_per_hour": 50.0},
        DEFAULT | {"uplink_mbps": 0},
        DEFAULT | {"orders_per_hour": 101},
        DEFAULT | {"unknown": 0},
    ],
)
def test_invalid_inputs(bad):
    with pytest.raises(ValueError):
        run("ST-03", "NORMAL", bad)


def test_flapping_early_drain_is_incomplete():
    result = run("ST-03", "FLAPPING", DEFAULT | {"orders_per_hour": 1, "uplink_mbps": 100})
    metrics = result["metrics"]
    assert metrics["pending_bytes"] == 0 and metrics["recovery_seconds"] == 240
    assert metrics["disconnects"] == metrics["reconnects"] == metrics["resumes"] == 1
    assert not result["passed"] and result["issues"] == ["RESUME_INCOMPLETE"]
    assert "断连 1 次，重连 1 次，续传 1 次" in result["summary"]
    assert "各 3 次" in result["summary"]


def test_flapping_reconnect_between_files_is_not_a_resume(monkeypatch):
    # At 24 Mbit/s the first 45 MB file finishes at exactly 15 s.
    monkeypatch.setattr("pilot.endurance_model.BREAKS", ((15, 135), (1111, 1181), (3607, 3667)))
    result = run("ST-03", "FLAPPING", DEFAULT)
    metrics = result["metrics"]
    assert metrics["disconnects"] == metrics["reconnects"] == 3
    assert metrics["resumes"] == 2
    assert not result["passed"] and result["issues"] == ["RESUME_INCOMPLETE"]


def test_load_edges():
    result = run("RC-02", "NORMAL", DEFAULT | {"orders_per_hour": 60, "uplink_mbps": 100})
    assert result["passed"] and result["metrics"]["outage_count"] == 1440
    crowded = run("RC-02", "NORMAL", DEFAULT | {"orders_per_hour": 100})
    assert not crowded["passed"] and "STATION_BUSY" in crowded["issues"]
    low = run("RC-02", "NORMAL", DEFAULT | {"free_gb": 11})
    assert not low["passed"] and "NO_SPACE" in low["issues"]
    assert low["metrics"]["min_free_bytes"] >= 10 * GB
    sparse = run("ST-03", "NORMAL", DEFAULT | {"orders_per_hour": 1, "uplink_mbps": 100})
    assert sparse["passed"] and sparse["metrics"]["outage_count"] == 24
    assert sparse["metrics"]["recovery_new"] == 1
    with pytest.raises(ValueError):
        run("ST-04", "NORMAL")
    with pytest.raises(ValueError):
        run("ST-03", "UNKNOWN")


@pytest.mark.parametrize("name", ["orders.csv", "samples.csv", "windows.csv", "report.json"])
def test_replay_detects_mismatch(tmp_path, name):
    folder = tmp_path / "trace"
    report = export(folder, "ST-03", "NORMAL")
    path = folder / name
    if name == "report.json":
        report["production_open"] = 1
        path.write_bytes(json.dumps(report).encode())
    else:
        data = path.read_bytes().replace(b"0", b"1", 1)
        path.write_bytes(data)
        report["metrics"][path.stem + "_sha256"] = sha256(data).hexdigest()
        (folder / "report.json").write_bytes(json.dumps(report).encode())
    with pytest.raises(ValueError, match="MISMATCH"):
        verify(folder)


def test_cli(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "trace"
    monkeypatch.setattr(sys, "argv", ["model", "--output", str(folder), "--scenario", "FLAPPING"])
    assert main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["passed"]
    with pytest.raises(SystemExit) as err:
        main()
    assert err.value.code == 2
    monkeypatch.setattr(sys, "argv", ["model", "--verify", str(folder)])
    assert main() == 0
    assert json.loads(capsys.readouterr().out) == report
    monkeypatch.setattr(
        sys, "argv", ["model", "--output", str(tmp_path / "fault"), "--scenario", "SHIFT_GAP"]
    )
    assert main() == 1

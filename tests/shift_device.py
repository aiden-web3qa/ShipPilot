"""Step 18, first-shift boundary checks. A simulated trial must never permit production."""

import json
import os
from pathlib import Path

import pytest

from core.common import digest
from pilot import shift_device
from pilot.ports import FRAMES


def exercise(station, scenario):
    result = shift_device.check(station, scenario)
    assert result["simulated"] and result["station"] == station and result["scenario"] == scenario
    body = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
    assert "SIM-" not in body and "Users" not in body and ".ts" not in body
    assert digest(result) == digest(json.loads(body, parse_float=lambda _: pytest.fail("non-integer")))
    out = Path(os.environ.get("SHIFT_REPORT", "artifacts/shift")) / "devices" / station
    out.mkdir(parents=True, exist_ok=True)
    (out / (scenario + ".json")).write_text(body, "utf8")
    return result


@pytest.mark.parametrize("station", ["ST-03", "RC-02"])
def test_T18_boundary_recovery(station):
    data = exercise(station, "NORMAL")
    m = data["metrics"]
    assert data["passed"] and not data["issues"] and not m["quarantined"]
    assert m["boundary_ok"] and m["binding_ok"] and m["files_ok"]
    assert m["verified_files"] == m["expected_files"] == 4
    assert [r["label"] for r in m["orders"]] == ["前单", "后单"]
    assert len({r["manifest_sha256"] for r in m["orders"]}) == 2
    assert m["worst_first_ms"] == max(r["first_ms"] for r in m["orders"]) <= 1000
    hashes = set()
    for r in m["orders"]:
        assert digest(r["seal"]) == r["manifest_sha256"]
        assert r["passed"] and not r["issues"] and r["binding_version"] == m["binding_version"]
        assert len(r["manifest_sha256"]) == 64 and r["scan_ok"]
        assert r["locked_g"] == r["reference_g"]
        assert r["lock_at_ms"] > 0 and r["lock_error_ms"] <= 200
        assert set(r["streams"]) == {"top", "side"}
        for stream in r["streams"].values():
            assert stream["frames"] == FRAMES and stream["bytes"] > 0
            assert stream["verified"] and len(stream["sha256"]) == 64
            hashes.add(stream["sha256"])
    assert len(hashes) == 4


@pytest.mark.parametrize("station", ["ST-03", "RC-02"])
def test_T18_04_matched_counts_do_not_hide_swapped_assets(station):
    data = exercise(station, "MISBIND")
    m = data["metrics"]
    assert not data["passed"] and not m["binding_ok"]
    assert m["quarantined"] == ["前单", "后单"]
    assert m["verified_files"] == 0
    assert all("错绑" in "".join(r["issues"]) for r in m["orders"])
    # No file was lost. The amount of evidence alone cannot establish ownership.
    assert sum(len(r["streams"]) for r in m["orders"]) == m["expected_files"]


@pytest.mark.parametrize(
    "scenario,reason",
    [
        ("MAIN_STOP", "主路停写"),
        ("FOREIGN_FRAME", "相邻包裹"),
        ("STALE_BINDING", "绑定版本"),
        ("SCALE_DRIFT", "锁重偏差"),
        ("SCAN_SPLIT", "扫码"),
        ("FILE_CHANGED", "摘要"),
    ],
)
@pytest.mark.parametrize("station", ["ST-03", "RC-02"])
def test_T18_fault_quarantines_only_affected_order(station, scenario, reason):
    data = exercise(station, scenario)
    m = data["metrics"]
    assert not data["passed"] and reason in "".join(data["issues"])
    assert m["orders"][0]["passed"] and not m["orders"][1]["passed"]
    assert m["quarantined"] == ["后单"]
    if scenario == "STALE_BINDING":
        assert not m["binding_ok"] and m["orders"][1]["binding_version"] != m["binding_version"]
    elif scenario == "SCALE_DRIFT":
        assert m["orders"][1]["locked_g"] == 2285
    elif scenario == "FILE_CHANGED":
        assert not m["files_ok"] and m["verified_files"] == 3
    elif scenario in ("MAIN_STOP", "FOREIGN_FRAME"):
        assert not m["boundary_ok"]
    elif scenario == "SCAN_SPLIT":
        assert not m["orders"][1]["scan_ok"] and not m["orders"][1]["streams"]


@pytest.mark.parametrize(
    "station,scenario",
    [("BACKUP-OUT", "NORMAL"), ("ST-03", "../"), ("RC-02", None), ([], "NORMAL")],
)
def test_T18_reject_unsafe_trial_parameters(station, scenario):
    with pytest.raises(ValueError, match="INVALID_TRIAL"):
        shift_device.check(station, scenario)


def test_T18_changed_trial_manifest_never_accepted(monkeypatch):
    original = shift_device.finish

    def rewrite(path):
        final = original(path)
        if path.name == "1.json.part":
            doc = json.loads(final.read_bytes())
            doc["locked_g"] += 10
            final.write_text(json.dumps(doc), "utf8")
        return final

    monkeypatch.setattr(shift_device, "finish", rewrite)
    m = shift_device.check("ST-03", "NORMAL")
    assert not m["passed"] and m["metrics"]["quarantined"] == ["后单"]
    assert "清单" in "".join(m["issues"])


def test_T18_disk_failure_closed_without_leaking_local_path(monkeypatch):
    def fail(_):
        raise OSError("C:/Users/operator/simulation")

    monkeypatch.setattr(shift_device, "finish", fail)
    data = shift_device.check("RC-02", "NORMAL")
    assert not data["passed"] and data["issues"] and "Users" not in str(data)
    assert not data["metrics"]["files_ok"] and data["metrics"]["verified_files"] == 0

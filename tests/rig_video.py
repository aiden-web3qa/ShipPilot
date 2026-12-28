"""Synthetic 1080p load, stream isolation and fail-closed checks."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.common import digest
from pilot import rig_video as video

SITES = ("ST-03", "RC-02")


def exercise(station, channels, scenario):
    result = video.check(station, channels, scenario)
    assert result["simulated"] and not result["production_open"] and not result["field_signed"]
    assert (
        result["station"] == station and result["channels"] == channels and result["scenario"] == scenario
    )
    payload = json.dumps(result, allow_nan=False, ensure_ascii=False, indent=2)
    assert "Users" not in payload and ".ts" not in payload and "upload.bin" not in payload
    assert digest(result) == digest(json.loads(payload, parse_float=lambda _: pytest.fail("non-integer")))
    root = Path(os.environ.get("RIG_REPORT", "artifacts/rig")) / "video" / station
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{channels}-{scenario}.json").write_text(payload + "\n", "utf8")
    return result


@pytest.mark.parametrize("station", SITES)
@pytest.mark.parametrize("channels", [2, 3, 4])
def test_RV01_parallel_1080p_h264_spool_and_decode(station, channels):
    result = exercise(station, channels, "NORMAL")
    assert result["passed"], result["issues"]
    m = result["metrics"]
    assert (m["width"], m["height"], m["fps"]) == (1920, 1080, 10)
    assert m["encoder"] == "libx264" and m["upload_verified"]
    assert m["upload_bytes"] == 3_600_000 and 21600 <= m["upload_kbps"] <= 24000
    assert m["duration_ms"] >= 1200
    assert m["gap_count"] == m["foreign_frames"] == m["worst_offset_ms"] == 0
    rows = m["streams"]
    assert len(rows) == len({r["sha256"] for r in rows}) == channels
    assert m["encoded_bytes"] == sum(r["bytes"] for r in rows) > 0
    assert m["worst_first_ms"] == max(r["first_ms"] for r in rows) <= 1000
    for n, row in enumerate(rows, 1):
        assert row["channel"] == n and row["passed"] and row["frames"] == 12
        assert len(row["sha256"]) == 64 and not row["issues"] and row["file_kbps"] > 0
        assert row["record_ms"] >= 1200 and 900 <= row["actual_fps_x100"] <= 1000


@pytest.mark.parametrize("scenario", ["FRAME_GAP", "FOREIGN_FRAME", "CLOCK_SKEW"])
def test_RV02_only_one_stream_fails_and_other_views_remain_readable(scenario):
    result = exercise("ST-03", 4, scenario)
    assert not result["passed"] and result["issues"]
    m = result["metrics"]
    damaged, *other = m["streams"]
    assert not damaged["passed"] and len(other) == 3 and all(row["passed"] for row in other)
    assert all(row["frames"] == 12 for row in other)
    assert m["upload_verified"]
    if scenario == "FRAME_GAP":
        assert m["gap_count"] == 1 and damaged["gaps"] == [[600, 700]] and damaged["frames"] == 11
        assert m["foreign_frames"] == m["worst_offset_ms"] == 0
    elif scenario == "FOREIGN_FRAME":
        assert m["foreign_frames"] == 1 and damaged["frames"] == 12 and m["gap_count"] == 0
    else:
        assert damaged["max_offset_ms"] == m["worst_offset_ms"] == 350
        assert m["foreign_frames"] == m["gap_count"] == 0 and damaged["frames"] == 12


@pytest.mark.parametrize(
    "station,channels,scenario,seconds",
    [
        ("BACKUP-OUT", 2, "NORMAL", None),
        ("ST-03", 1, "NORMAL", None),
        ("RC-02", 5, "NORMAL", None),
        ("RC-02", 2.0, "NORMAL", None),
        ("ST-03", 2, "REAL", None),
        ("ST-03", 2, "NORMAL", 1),
        ("ST-03", 2, "NORMAL", 61),
        ("ST-03", 2, "NORMAL", True),
    ],
)
def test_RV03_unsupported_input_never_starts_trial(station, channels, scenario, seconds, monkeypatch):
    monkeypatch.setattr(video, "_trial", lambda *args: pytest.fail("started"))
    with pytest.raises(ValueError, match="INVALID_TRIAL"):
        video.check(station, channels, scenario, seconds=seconds)


def test_RV04_low_disk_stops_before_start(monkeypatch):
    monkeypatch.setattr(video.shutil, "disk_usage", lambda _: SimpleNamespace(free=1))
    monkeypatch.setattr(video, "_trial", lambda *args: pytest.fail("started"))
    res = video.check("ST-03", 2, "NORMAL")
    assert not res["passed"] and not res["metrics"]["streams"] and "空间" in res["issues"][0]


def test_RV05_io_error_no_path_and_temporary_files_removed(monkeypatch):
    roots = []

    def fail(path, *args):
        roots.append(path.parent)
        raise OSError("sensitive " + str(path))

    monkeypatch.setattr(video, "_copy", fail)
    res = video.check("ST-03", 2, "NORMAL")
    assert not res["passed"] and not res["metrics"]["upload_verified"]
    assert "sensitive" not in json.dumps(res) and len(roots) == 1 and not roots[0].exists()


def test_RV06_upload_digest_mismatch_blocks_even_when_all_streams_pass(monkeypatch):
    sha = video._sha
    monkeypatch.setattr(video, "_sha", lambda p: "0" * 64 if p.name == "upload.bin" else sha(p))
    res = video.check("RC-02", 2, "NORMAL")
    assert not res["passed"] and "补传回读" in res["issues"][0] and not res["metrics"]["upload_verified"]
    assert len(res["metrics"]["streams"]) == 2 and all(s["passed"] for s in res["metrics"]["streams"])


def test_RV07_bounded_longer_command_preserves_previous_report(tmp_path, monkeypatch):
    output = tmp_path / "sub" / "video.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["rig_video", "--station", "RC-02", "--channels", "3", "--seconds", "2", "--output", str(output)],
    )
    video.main()
    prior = output.read_bytes()
    report = json.loads(prior)
    assert report["passed"] and report["metrics"]["frames_per_channel"] == 20
    assert report["metrics"]["upload_bytes"] == 6_000_000
    with pytest.raises(SystemExit) as exc:
        video.main()
    assert exc.value.code == 2 and output.read_bytes() == prior

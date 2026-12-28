"""One signed offline simulation and restricted-device boundary cases. Never open a camera or COM port."""

import hashlib
import json
import shutil
import sys
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path

import pytest
import rfc8785

from core.common import Problem
from pilot import field_record as check
from pilot import field_station as st


@pytest.fixture(scope="module")
def parcel(tmp_path_factory):
    folder = tmp_path_factory.mktemp("combined") / "ok"
    item, pin = st.run(folder, package="冰袋箱", light="晚间")
    assert item["passed"], item["issues"]
    return folder, item, pin


def test_combined_signed_trial_rechecks_real_bytes_and_one_synthetic_receipt(parcel):
    path, item, pin = parcel
    assert check.verify(path, pin) == item
    assert len(item["serial"]["calibration"]) == 6
    assert item["camera"]["timing_origin"] == "scan"
    assert item["package"] == "冰袋箱" and item["light"] == "晚间"
    assert item["scanned"] and item["camera_simulated"] and item["serial_simulated"]
    assert not item["field_signed"] and not item["production_open"]
    assert item["lane"]["evidence"]["net_g"] == 1800
    assert item["lane"]["evidence"]["receipts"] == 1
    assert item["lane"]["evidence"]["next_blocked"] == "TRIAL_LIMIT"
    assert (path / "scan.json").is_file() and set(item["files"]) == {"top.ts", "side.ts"}


@pytest.mark.parametrize(
    "change", ["oversize", "damaged", "wrong_hash", "signature", "removed", "extra", "altered", "swap"]
)
def test_evidence_does_not_survive_alteration(parcel, tmp_path, change):
    source, _, pin = parcel
    path = shutil.copytree(source, tmp_path / "trial")
    doc = path / "report.json"
    media = path / "clips/top.ts"
    if change == "oversize":
        doc.write_bytes(b"x" * (check.MAX_REPORT + 1))
    elif change == "damaged":
        doc.write_bytes(doc.read_bytes() + b" ")
    elif change == "wrong_hash":
        pin = "0" * 64
    elif change == "signature":
        blob = json.loads(doc.read_bytes())
        blob["signature"] = "0" * 128
        doc.write_bytes(rfc8785.dumps(blob))
        pin = hashlib.sha256(doc.read_bytes()).hexdigest()
    elif change == "removed":
        media.unlink()
    elif change == "extra":
        (path / "clips/foreign.ts").write_bytes(b"x")
    elif change == "altered":
        with media.open("ab") as f:
            f.write(b"trailing")
    elif change == "swap":
        shutil.copyfile(path / "clips/side.ts", media)
    with pytest.raises(ValueError):
        check.verify(path, pin)


@pytest.mark.parametrize(
    "what",
    [
        "elevation",
        "lane",
        "missing_step",
        "fake_camera",
        "weight_trace",
        "no_zero",
        "cross_station",
        "timing",
        "double",
        "receipt",
        "wrong_gross",
        "wrong_parcel",
        "no_scan",
        "camera_file",
        "bad_scene",
        "clock",
        "fault",
        "timer",
        "drift",
    ],
)
def test_even_newly_signed_success_requires_coherent_evidence(parcel, what):
    item = deepcopy(parcel[1])
    first = item["camera"]["streams"][0]
    weight = item["serial"]["calibration"][2]
    e = item["lane"]["evidence"]
    if what == "elevation":
        item["production_open"] = True
    elif what == "lane":
        item["lane"]["simulated"] = False
    elif what == "missing_step":
        item["lane"]["steps"].pop()
    elif what == "fake_camera":
        item["camera_simulated"] = False
    elif what == "weight_trace":
        weight["trace"][5]["mg"] = 3
    elif what == "no_zero":
        weight["zero_before"] = False
    elif what == "cross_station":
        item["station"] = "RC-02"
    elif what == "timing":
        first["first_ms"] = 1001
    elif what == "double":
        e["used"] = 2
    elif what == "receipt":
        e["receipts"] = 0
    elif what == "wrong_gross":
        e["locked_g"] = 2279
    elif what == "wrong_parcel":
        item["serial"]["tracking"] = "OUT-0082"
    elif what == "no_scan":
        item["scanned"] = False
    elif what == "camera_file":
        first["file"] = "../top.ts"
    elif what == "bad_scene":
        item["package"] = "标签缺失"
    elif what == "clock":
        item["ended"] = "2000-01-01T00:00:00.000Z"
    elif what == "fault":
        item["fault"] = "NO_ZERO"
    elif what == "timer":
        item["camera"]["timing_passed"] = False
    elif what == "drift":
        first["max_read_ms"] = 401
    with pytest.raises(ValueError):
        check.check(item)


@pytest.mark.parametrize(
    "fault", ["SCALE_DRIFT", "SCALE_DISCONNECT", "WRONG_BARCODE", "NO_ZERO", "BAD_CRC", "WRONG_DEVICE"]
)
def test_no_scan_no_media_no_order(tmp_path, monkeypatch, fault):
    monkeypatch.setattr(st.video, "capture", lambda *a, **kw: pytest.fail("unexpected video"))
    monkeypatch.setattr(st, "run_lane", lambda *a: pytest.fail("unexpected order"))
    folder = tmp_path / "fault"
    report, pin = st.run(folder, fault=fault)
    assert check.verify(folder, pin) == report
    assert not report["passed"] and not report["scanned"] and not report["files"]
    assert "SERIAL_CHECK" in report["issues"] and report["lane"] is None


def test_late_camera_failure_keeps_both_clips_without_creating_order(tmp_path, monkeypatch):
    monkeypatch.setattr(st, "run_lane", lambda *a: pytest.fail("unexpected order"))
    folder = tmp_path / "stopped"
    report, pin = st.run(folder, visual="FRAME_GAP")
    assert not report["passed"] and report["scanned"] and report["lane"] is None
    assert "CAMERA_CHECK" in report["issues"] and len(report["files"]) == 2
    assert check.verify(folder, pin) == report


def test_abort_before_sensor_start_requires_local_operator(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    cfg = real_profile()
    monkeypatch.setattr(st.wire, "run_serial", lambda *a, **kw: pytest.fail("no USB"))
    with pytest.raises(ValueError, match="OPERATOR_REQUIRED"):
        st.run(tmp_path / "before", cameras=cfg)
    report, pin = st.run(tmp_path / "stop", cameras=cfg, prompt=lambda message: False)
    assert report["issues"] == ["OPERATOR_CANCELLED"] and not report["camera_simulated"]
    assert not check.verify(tmp_path / "stop", pin)["passed"]


def real_profile():
    return json.loads(
        Path("config/sites/field_camera.example.json")
        .read_text("utf8")
        .replace("vid_0000", "vid_046d")
        .replace("replace-", "TEST")
    )


@pytest.mark.parametrize("serial,camera", [(False, True), (True, False), (True, True)])
def test_cross_device_handoff_with_injected_drivers_only(parcel, tmp_path, monkeypatch, serial, camera):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    source, original, _ = parcel
    profile = {
        "scanner": {"vid": 1, "pid": 1, "serial": "G1"},
        "scale": {"vid": 1, "pid": 2, "serial": "S2"},
        "protocol": "ST-GS-ASCII-1",
    }
    status = []

    def read(cfg, scenario, on_step, on_scan):
        assert (cfg is not None) == serial
        row = deepcopy(original["serial"])
        row["simulated"] = not serial
        assert on_scan(12345678)
        return row

    def record(output, cfg, scenario, *, scan_ns, worker=None):
        assert (cfg is not None) == camera and scan_ns == 12345678
        assert bool(worker) == camera
        row = deepcopy(original["camera"])
        row["simulated"] = not camera
        shutil.copytree(source / "clips", output)
        return row

    def lane(tracking, locked):
        status.append((tracking, locked))
        return original["lane"]

    monkeypatch.setattr(st.wire, "run_serial", read)
    monkeypatch.setattr(st.video, "capture", record)
    monkeypatch.setattr(st.video, "preload", lambda: nullcontext(True))
    monkeypatch.setattr(st, "run_lane", lane)
    report, _ = st.run(
        tmp_path / "session",
        serial=profile if serial else None,
        cameras=real_profile() if camera else None,
        prompt=lambda msg: True,
    )
    assert report["passed"] and report["simulated"] and not report["field_signed"]
    assert status == [("OUT-0081", 2280)]
    assert "G1" not in json.dumps(report["serial"])
    if serial and camera:
        report["serial"]["parcel"]["scan_to_lock_ms"] = 31000
        assert "WEIGHT_OUTSIDE_VIDEO" in check.gate(report)


def test_invalid_real_profile_never_reaches_simulation(tmp_path):
    with pytest.raises(ValueError):
        st.run(tmp_path / "blocked", cameras={})
    with pytest.raises(ValueError, match="SIMULATION_ONLY"):
        st.run(tmp_path / "blocked", cameras=real_profile(), fault="BAD_CRC")
    assert not (tmp_path / "blocked").exists()


@pytest.mark.parametrize("raw", [b"null", b'{"camera":true,"camera":false}', b"[]", b"X" * 8193])
def test_explicit_profile_must_not_parse_as_default(tmp_path, raw):
    path = tmp_path / "cfg.json"
    path.write_bytes(raw)
    with pytest.raises((Problem, ValueError)):
        st._load(path)


def test_no_overwrite_when_repeated(parcel):
    folder, original, pin = parcel
    with pytest.raises(FileExistsError):
        st.run(folder)
    assert check.verify(folder, pin) == original


def test_interrupted_or_failed_runs_never_disappear(tmp_path):
    folder = tmp_path / "partial"
    folder.mkdir()
    (folder / "started.json").write_text("{}")
    (folder / "scan.json").write_text("{}")
    st.run(tmp_path / "fault", fault="NO_ZERO")
    summary = st.summarize(tmp_path)
    assert not summary["authenticated"]
    assert summary["interrupted"] == summary["interrupted_after_scan"] == 1
    assert summary["completed"] == summary["groups"][0]["failed"] == 1


def test_summary_counts_missing_late_and_distinct_scenes(parcel):
    batch = [deepcopy(parcel[1]) for _ in range(4)]
    for n, item in enumerate(batch):
        item["attempt"] = str(n) * 32
        item["camera"]["streams"][0]["first_ms"] = [900, 650, 1001, 0][n]
    batch[1]["light"] = "早间"
    batch[2]["passed"] = batch[3]["passed"] = False
    batch[3]["camera"] = None
    result = check.statistics(batch)[0]
    assert (result["scans"], result["over_1s"], result["missing"], result["failed"]) == (4, 1, 1, 2)
    assert (result["p50_ms"], result["p95_ms"], result["max_ms"], result["scenes"]) == (900, 1001, 1001, 2)
    with pytest.raises(ValueError, match="DUPLICATE_ATTEMPT"):
        check.statistics(batch + [batch[0]])


def test_stopped_camera_never_falls_back(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    def unavailable():
        raise RuntimeError("private-serial-123")

    monkeypatch.setattr(st.video, "preload", unavailable)
    monkeypatch.setattr(st.wire, "run_serial", lambda *a, **kw: pytest.fail("unexpected scan"))
    report, pin = st.run(tmp_path / "offline", cameras=real_profile(), prompt=lambda _: True)
    assert not report["passed"] and report["camera"] is None and report["lane"] is None
    assert "private-serial-123" not in json.dumps(report)
    assert check.verify(tmp_path / "offline", pin) == report


def test_cli_exit_codes_and_wrong_hash(tmp_path, monkeypatch):
    folder = tmp_path / "trial"

    def cli(*args):
        monkeypatch.setattr(sys, "argv", ["field_station", *map(str, args)])
        return st.main()

    assert cli("--output", folder, "--fault", "SCALE_DRIFT") == 1
    assert cli("--output", folder) == 2
    pin = hashlib.sha256((folder / "report.json").read_bytes()).hexdigest()
    assert cli("--verify", folder, "--sha256", pin) == 1
    assert cli("--verify", folder, "--sha256", "0" * 64) == 2
    assert cli("--verify", folder, "--output", folder) == 2
    assert cli("--summary", tmp_path) == 1

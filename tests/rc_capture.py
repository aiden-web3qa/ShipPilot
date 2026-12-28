"""RC-02 capture acceptance. Virtual ports and frame sources only; no access to real devices."""

import hashlib
import json
import shutil
import subprocess
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import av
import pytest

from core.common import digest, now, utc
from pilot import field_camera as video
from pilot import field_serial as wire
from pilot import rc_capture as rc
from pilot import rc_capture_serial as sensor
from tests.field_camera import config as camera_template
from tests.field_serial import Driver
from tests.field_serial import profile as serial_template


def envelope(serial=None, cameras=None, fault="NORMAL", visual="NORMAL"):
    return dict(
        format="return-attempt/1",
        station="RC-02",
        attempt=uuid4().hex,
        started=utc(now()),
        serial_simulated=serial is None,
        camera_simulated=cameras is None,
        simulated=True,
        field_signed=False,
        production_open=False,
        profile_sha256=rc.profile(serial, cameras),
        package="普通箱",
        light="早间",
        fault=fault,
        visual=visual,
        issues=[],
    )


@pytest.fixture(scope="module")
def captured(tmp_path_factory):
    folder = tmp_path_factory.mktemp("return-normal")
    report = envelope()
    rc.sample(report, folder)
    assert not report["issues"]
    return folder, report


def test_scanner_scale_and_two_decoded_return_originals(captured):
    folder, report = captured
    assert json.loads((folder / "scan.json").read_bytes()) == {
        "tracking": "IN-9016",
        "station": "RC-02",
        "at": report["scan_at"],
        "attempt": report["attempt"],
    }
    assert report["serial"]["tracking"] == "IN-9016" and report["serial"]["locked_g"] == 2280
    assert report["serial"]["parcel"]["scan_to_lock_ms"] == 1461
    assert report["serial"]["parcel"]["zero_after"] and report["serial"]["parcel"]["zero_before"]
    assert len(report["serial"]["calibration"]) == 6
    assert len(set(report["files"].values())) == 2
    assert rc.validate(folder, report) == digest({k: report[k] for k in rc.SOURCE_FIELDS})
    for index, row in enumerate(report["camera"]["streams"], 9):
        assert row["verified"] and row["frames"] == 20
        file = folder / "clips" / row["file"]
        assert row["sha256"] == hashlib.sha256(file.read_bytes()).hexdigest()
        with av.open(str(file)) as stream:
            assert len(stream.streams) == 1
            for i, frame in enumerate(stream.decode(video=0)):
                tag, seq, ms = video._marker(frame.to_image())
                assert tag & 15 == index and tag >> 4 == rc._token(report["attempt"])
                assert seq == i and ms == 100 * i


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("SCAN_DISCONNECT", "SCAN_DISCONNECT"),
        ("SCALE_DISCONNECT", "SCALE_DISCONNECT"),
        ("WRONG_DEVICE", "WRONG_DEVICE"),
        ("WRONG_BARCODE", "WRONG_BARCODE"),
        ("OVERLOAD", "OVERLOAD"),
        ("SCALE_DRIFT", "SCALE_DRIFT"),
        ("NO_ZERO", "NO_ZERO"),
        ("BAD_CRC", "CRC"),
        ("MULTIPLE_SCANS", "MULTIPLE_SCANS"),
    ],
)
def test_rejection_before_valid_scan_has_no_camera_side_effects(tmp_path, fault, reason):
    report = envelope(fault=fault)
    rc.sample(report, tmp_path)
    assert report["issues"] == ["SERIAL_CHECK", "NOT_RECORDED", reason]
    assert not report["scanned"] and report["serial"]["tracking"] is None
    assert not list(tmp_path.iterdir()) and not report["files"]
    assert "OUT-0081" not in json.dumps(report)


@pytest.mark.parametrize(
    ("fault", "reason"), [("PARCEL_DISCONNECT", "SCALE_DISCONNECT"), ("PARCEL_DRIFT", "SCALE_DRIFT")]
)
def test_post_scan_weigh_failure_retains_originals(tmp_path, fault, reason):
    report = envelope(fault=fault)
    rc.sample(report, tmp_path)
    assert report["issues"] == ["SERIAL_CHECK", reason]
    assert report["scanned"] and report["serial"]["failed_step"] == "PARCEL"
    assert (tmp_path / "scan.json").is_file() and len(report["files"]) == 2
    with pytest.raises(ValueError):
        rc.validate(tmp_path, report)


@pytest.mark.parametrize(
    ("visual", "msg"),
    [("FRAME_GAP", "缺帧"), ("OCCLUDED", "遮挡"), ("FOREIGN_FRAME", "混入"), ("CLOCK_SKEW", "偏差")],
)
def test_late_or_corrupt_camera_never_validates(tmp_path, visual, msg):
    report = envelope(visual=visual)
    rc.sample(report, tmp_path)
    assert report["issues"][0] == "CAMERA_CHECK" and any(msg in s for s in report["issues"])
    assert report["serial"]["locked_g"] == 2280 and sorted(report["files"]) == ["side.ts", "top.ts"]
    with pytest.raises(ValueError):
        rc.validate(tmp_path, report)


@pytest.mark.parametrize(
    "mode",
    ["alter_scan", "rename", "change_video", "extra", "missing", "swap", "forged_attempt", "shrink_size"],
)
def test_local_file_reconciliation(tmp_path, captured, mode):
    folder, report = captured
    report = deepcopy(report)
    dest = tmp_path / "copy"
    shutil.copytree(folder, dest)
    clips = dest / "clips"
    scan = dest / "scan.json"
    if mode == "alter_scan":
        scan.write_bytes(scan.read_bytes().replace(b"IN-9016", b"IN-XXXX"))
    if mode == "rename":
        (clips / "top.ts").rename(clips / "unused.ts")
    if mode == "change_video":
        with (clips / "top.ts").open("ab") as f:
            f.write(b" ")
    if mode == "missing":
        (clips / "side.ts").unlink()
    if mode == "extra":
        (clips / "new.ts").write_bytes(b"unclaimed")
    if mode == "swap":
        first, second = [clips / name for name in ("top.ts", "side.ts")]
        left, right = first.read_bytes(), second.read_bytes()
        first.write_bytes(right)
        second.write_bytes(left)
        for row in report["camera"]["streams"]:
            raw = (clips / row["file"]).read_bytes()
            row["sha256"] = report["files"][row["file"]] = hashlib.sha256(raw).hexdigest()
            row["bytes"] = len(raw)
    if mode == "forged_attempt":
        old = report["attempt"]
        # Ensure a different visible token, avoiding reliance on random collisions.
        for attempt in ("a" * 32, "b" * 32):
            if rc._token(attempt) != rc._token(old):
                break
        report["attempt"] = attempt
        scan.write_bytes(scan.read_bytes().replace(old.encode("ascii"), attempt.encode("ascii")))
    if mode == "shrink_size":
        report["camera"]["streams"][0]["bytes"] -= 1
    with pytest.raises(ValueError):
        rc.validate(dest, report)


@pytest.mark.parametrize(
    "changes",
    [
        {"station": "ST-03"},
        {"field_signed": True},
        {"production_open": True},
        {"simulated": False},
        {"serial_simulated": False},
        {"camera_simulated": False},
        {"serial_simulated": False, "camera_simulated": False},
        {"profile_sha256": "0" * 64},
        {"visual": "BYPASS"},
        {"fault": "UNKNOWN"},
        {"attempt": "../folder"},
        {"format": "station-attempt/1"},
    ],
)
def test_role_and_configuration_checks_before_any_capture(tmp_path, changes):
    with pytest.raises(ValueError):
        rc.sample(envelope() | changes, tmp_path)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "mode",
    [
        "station",
        "shipment",
        "weight",
        "trace",
        "reference",
        "view",
        "timing",
        "late_lock",
        "early_lock",
        "fake_overwrite",
        "frames",
        "type",
        "tier",
    ],
)
def test_report_semantics(captured, mode):
    folder, report = captured
    report = deepcopy(report)
    serial, camera = report["serial"], report["camera"]
    top = camera["streams"][0]
    if mode == "station":
        camera["station"] = "ST-03"
    if mode == "shipment":
        serial["tracking"] = "OUT-0081"
    if mode == "weight":
        serial["locked_g"] += 5
    if mode == "trace":
        serial["parcel"]["trace"][7]["mg"] += 200_000
    if mode == "reference":
        serial["calibration"].reverse()
    if mode == "view":
        top["role"] = "side"
    if mode == "timing":
        top["max_gap_ms"] = 400
    if mode == "late_lock":
        serial["parcel"]["scan_to_lock_ms"] = 3000
    if mode == "early_lock":
        serial["parcel"]["scan_to_lock_ms"] = 1
    if mode == "fake_overwrite":
        camera["simulated"] = False
    if mode == "frames":
        top["frames"] -= 1
    if mode == "type":
        top["seconds"] = True
    if mode == "tier":
        camera["field_signed"] = True
    with pytest.raises(ValueError):
        rc.validate(folder, report)


def test_reusing_an_output_directory_is_rejected(tmp_path):
    existing = tmp_path / "scan.json"
    existing.write_bytes(b"previous")
    with pytest.raises(ValueError, match="NOT_EMPTY"):
        rc.sample(envelope(), tmp_path)
    assert existing.read_bytes() == b"previous"


@pytest.mark.parametrize(
    "mode", ["no_scale", "no_video", "duplicate_port", "url", "duplicate_view", "bad_serial", "placeholder"]
)
def test_no_mixed_or_unsafe_devices(mode):
    serial, cameras = serial_template(), camera_template()
    if mode == "no_scale":
        serial = None
    if mode == "no_video":
        cameras = None
    if mode == "duplicate_port":
        serial["scanner"] = serial["scale"]
    if mode == "url":
        cameras["side"] = "http://example.invalid"
    if mode == "duplicate_view":
        cameras["side"] = cameras["top"].upper()
    if mode == "bad_serial":
        serial["scanner"]["serial"] = "COM1://"
    if mode == "placeholder":
        serial["scanner"]["serial"] = "REPLACE-SCANNER"
    with pytest.raises(ValueError):
        rc.profile(serial, cameras)


@pytest.mark.parametrize("mode", ["cancel", "invalid_operator", "fault", "visual"])
def test_local_gate_before_arming_camera(tmp_path, monkeypatch, mode):
    serial, cameras = serial_template(), camera_template()
    report = envelope(serial, cameras)
    monkeypatch.setattr(video, "preload", lambda: pytest.fail("unexpected camera"))
    monkeypatch.setattr(wire, "_watchdog", lambda *a, **kw: pytest.fail("unexpected port"))
    if mode == "cancel":
        rc.sample(report, tmp_path, serial, cameras, lambda msg: False)
        assert report["issues"] == ["OPERATOR_CANCELLED"]
        return
    if mode == "fault":
        report["fault"] = "SCALE_DRIFT"
    if mode == "visual":
        report["visual"] = "FRAME_GAP"
    with pytest.raises(ValueError):
        rc.sample(
            report, tmp_path, serial, cameras, None if mode == "invalid_operator" else lambda msg: True
        )


@pytest.mark.parametrize(
    ("scan", "code"),
    [
        (b"OUT-0081\r\n", "WRONG_BARCODE"),
        (b"IN-9016\r\nIN-9016\r\n", "MULTIPLE_SCANS"),
        (b"\xff\r\n", "INVALID_BARCODE"),
        (b"IN-9016", "PARTIAL_TIMEOUT"),
        (b"", "SCAN_TIMEOUT"),
    ],
)
def test_usb_scanner_rejects_unexpected_data_without_trigger(monkeypatch, scan, code):
    driver = Driver(monkeypatch)
    driver.scan = scan
    data = sensor._attempt(
        driver.cfg, "NORMAL", lambda _m: True, lambda _ns: pytest.fail("unexpected capture")
    )
    assert data["issues"] == [code] and not data["passed"]
    assert all(device.closed for device in driver.opened)


@pytest.mark.parametrize("protocol", [wire.ASCII, wire.CRC])
def test_two_scale_protocols_with_virtual_usb_and_real_return_framing(monkeypatch, protocol):
    driver = Driver(monkeypatch, protocol)
    driver.scan = b"IN-9016\r\n"
    events = []
    prompts = []

    def accept(message):
        prompts.append(message)
        return True

    def trigger(ns):
        events.append(ns)
        return True

    data = sensor._attempt(driver.cfg, "NORMAL", accept, trigger)
    assert rc._serial_ok(data, False) and len(events) == 1 and len(prompts) == 22
    assert data["tracking"] == "IN-9016" and data["protocol"] == protocol
    assert "OUT-0081" not in str(prompts) and "IN-9016" in str(prompts)
    assert len(driver.opened) == 2 and all(device.closed for device in driver.opened)
    assert "PRIVATE-" not in str(data) and "COM11" not in str(data)


@pytest.mark.parametrize("kind", ["driver", "timeout", "camera"])
def test_no_virtual_fallback_on_native_error(monkeypatch, tmp_path, kind):
    serial, cameras = serial_template(), camera_template()
    report = envelope(serial, cameras)
    monkeypatch.setattr(video, "preload", lambda: nullcontext(object()))

    def dead(*args, **kwargs):
        if kind == "timeout":
            raise wire._Abort("SERIAL_TIMEOUT")
        raise OSError("PRIVATE-DEVICE-DETAILS")

    monkeypatch.setattr(wire, "_watchdog", dead)
    if kind == "camera":
        monkeypatch.setattr(video, "preload", dead)
    rc.sample(report, tmp_path, serial, cameras, lambda _msg: True)
    assert report["issues"] and report["camera"] is None and not report["files"]
    assert not report["serial_simulated"] and not report["camera_simulated"]
    assert "PRIVATE-" not in json.dumps(report)


@pytest.mark.parametrize("mode", ["ok", "wrong_camera", "camera_timeout", "short_disk"])
def test_dual_directshow_path_with_injected_sources(monkeypatch, tmp_path, mode):
    # Use real mux/decode and the real branch's tag-free camera verification.
    # Neither COM nor DirectShow may access the host during this test.
    serial, cameras = serial_template(), camera_template()
    cameras["seconds"] = 2
    report = envelope(serial, cameras)
    monkeypatch.setattr(video, "preload", lambda: nullcontext(object()))

    def scripted_serial(config, fault, prompt, trigger):
        result = sensor._attempt(None, "NORMAL", None, trigger)
        result["simulated"] = False
        return result

    monkeypatch.setattr(sensor, "run", scripted_serial)
    monkeypatch.setattr(
        video, "_direct", lambda cfg, role: video._simulate(cfg, 17 if role == "top" else 18, "NORMAL")
    )

    def recorded(directory, config, origin, worker):
        assert worker is not None and config == cameras and (tmp_path / "scan.json").exists()
        if mode == "camera_timeout":
            raise subprocess.TimeoutExpired("mock", 1)
        rows = video._pair(directory, config, "NORMAL", origin)
        if mode == "wrong_camera":
            rows[0]["device_sha256"] = rows[1]["device_sha256"]
        return rows

    monkeypatch.setattr(video, "_isolate", recorded)
    if mode == "short_disk":
        monkeypatch.setattr(shutil, "disk_usage", lambda _p: SimpleNamespace(free=1024))
    rc.sample(report, tmp_path, serial, cameras, lambda _m: True)
    assert report["scanned"] and not report["camera"]["simulated"]
    if mode == "ok":
        assert not report["issues"]
        assert rc.validate(tmp_path, report)
    else:
        reason = {
            "wrong_camera": "WRONG_DEVICE",
            "camera_timeout": "CAMERA_TIMEOUT",
            "short_disk": "DISK_LOW",
        }[mode]
        assert reason in report["issues"]
    assert "PRIVATE-" not in str(report) and "device_pnp" not in str(report)


@pytest.mark.parametrize(
    "when", ["before", "approval", "preload", "driver", "instruction", "pending_scan", "save"]
)
def test_stop_never_opens_a_new_stream(monkeypatch, tmp_path, when):
    serial, cameras = serial_template(), camera_template()
    report = envelope(serial, cameras)
    visits = []
    stopped = when == "before"

    def accept(text):
        nonlocal stopped
        visits.append(text)
        if when == "approval" or when == "instruction" and text == "test step":
            stopped = True
        return True

    def preload():
        nonlocal stopped
        assert not stopped
        if when == "preload":
            stopped = True
        return nullcontext(object())

    def launch(config, step, trigger, *, target):
        nonlocal stopped
        assert not stopped
        if when == "driver":
            stopped = True
        if not step(None) or not step("test step"):
            raise wire._Abort("OPERATOR_CANCELLED")
        if when == "pending_scan":
            stopped = True
        assert not trigger(wire._ns())
        raise wire._Abort("SCAN_CALLBACK")

    original = rc.record.store

    def save(*args):
        nonlocal stopped
        value = original(*args)
        if when == "save":
            stopped = True
        return value

    monkeypatch.setattr(video, "preload", preload)
    monkeypatch.setattr(wire, "_watchdog", launch)
    monkeypatch.setattr(rc.record, "store", save)
    monkeypatch.setattr(rc, "_capture", lambda *a: pytest.fail("capture after stop"))
    rc.sample(report, tmp_path, serial, cameras, accept, cancelled=lambda: stopped)
    assert report["issues"][0] == "STOP_REQUESTED" and report["camera"] is None
    assert not report["files"] and not (tmp_path / "clips").exists()
    assert visits.count(None) == 0
    assert (when in {"pending_scan", "save"}) == report["scanned"] == (tmp_path / "scan.json").is_file()


def test_real_spawn_checks_permission_before_opening_ports():
    # Invalid config by construction. No path through this test can touch a real port.
    prompts = []

    def veto(message):
        prompts.append(message)
        return False

    with pytest.raises(ValueError, match="OPERATOR_CANCELLED"):
        wire._watchdog({}, veto, None, target=sensor._worker)
    assert prompts == [None]

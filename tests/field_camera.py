"""H01. Real branch is tested with injected frame sources only. Never open station devices."""

import hashlib
import io
import json
import subprocess
import threading
import time
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import av
import pytest
from PIL import Image

from pilot import field_camera as cam


def config():
    template = Path("config/sites/field_camera.example.json").read_text("utf8")
    return json.loads(
        template.replace('"seconds": 20', '"seconds": 5')
        .replace("vid_0000&pid_0000", "vid_046d&pid_0825")
        .replace("replace-", "TEST")
    )


def test_fc01_scan_starts_independent_parallel_clips(tmp_path):
    start = time.monotonic_ns()
    report = cam.capture(tmp_path / "views", scan_ns=start)
    assert report["passed"] and report["simulated"] and report["timing_origin"] == "scan", report
    assert not report["production_open"] and not report["field_signed"]
    assert [r["role"] for r in report["streams"]] == ["top", "side"]
    assert len({r["sha256"] for r in report["streams"]}) == 2
    for row in report["streams"]:
        path = tmp_path / "views" / row["file"]
        assert row["passed"] and row["verified"] and row["frames"] == 20
        assert row["width"] == 1920 and row["height"] == 1080
        assert row["max_gap_ms"] == 100
        assert row["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
        assert row["bytes"] == path.stat().st_size > 0
        assert row["first_ms"] >= row["received_ms"]
        assert row["flush_ms"] >= row["last_received_ms"] >= row["received_ms"]
        with av.open(path, format="mpegts") as media:
            assert not media.streams.audio and next(media.decode(video=0)).key_frame


@pytest.mark.parametrize(
    "scenario,problem",
    [
        ("FRAME_GAP", "缺帧"),
        ("FOREIGN_FRAME", "混入"),
        ("CLOCK_SKEW", "偏差"),
        ("OCCLUDED", "遮挡"),
    ],
)
def test_fc02_simulated_view_fault_never_passes(tmp_path, scenario, problem):
    report = cam.capture(tmp_path, scenario=scenario)
    assert report["simulated"] and not report["passed"] and report["timing_origin"] == "capture"
    assert any(problem in issue for issue in report["issues"]), report
    assert {r["passed"] for r in report["streams"]} == {False, True}


@pytest.mark.parametrize(
    "changes",
    [
        {"side": "USB Camera"},
        {"top": "http://test.invalid"},
        {"top": config()["side"].upper()},
        {"top": config()["top"] + ":audio=test"},
        {"width": 1920.0},
        {"height": 720},
        {"seconds": True},
        {"seconds": 31},
        {"fps": 12},
        {"station": "ST-01"},
        {"device_index": 1},
        {"side": None},
    ],
)
def test_fc03_no_friendly_names_or_duplicate_usb_or_unknown_options(tmp_path, monkeypatch, changes):
    monkeypatch.setattr(cam, "_isolate", lambda *args: pytest.fail("camera was requested"))
    with pytest.raises(ValueError):
        cam.capture(tmp_path, config() | changes)


def test_fc04_example_and_non_normal_scenario_cannot_open_devices(tmp_path, monkeypatch):
    monkeypatch.setattr(cam, "_isolate", lambda *args: pytest.fail("camera was requested"))
    with pytest.raises(ValueError):
        cam.capture(tmp_path, json.loads(Path("config/sites/field_camera.example.json").read_bytes()))
    with pytest.raises(ValueError):
        cam.capture(tmp_path, config(), "FRAME_GAP")
    with pytest.raises(ValueError):
        cam.capture(tmp_path, {})
    with pytest.raises(ValueError):
        cam.capture(tmp_path, scenario="USB")
    cam.validate_config(config())


def test_fc05_fails_closed_on_bad_scan_or_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(cam, "_isolate", lambda *args: pytest.fail("camera was requested"))
    for bad in (False, 0, time.monotonic_ns() + 100_000_000_000):
        with pytest.raises(ValueError):
            cam.capture(tmp_path, config(), scan_ns=bad)
    monkeypatch.setattr(cam.shutil, "disk_usage", lambda _: SimpleNamespace(free=1))
    report = cam.capture(tmp_path, config())
    assert not report["passed"] and not report["simulated"] and "空间" in report["issues"][0]


def test_fc06_no_overwrite_previous_recording(tmp_path):
    old = tmp_path / "top.ts"
    old.write_bytes(b"prior")
    with pytest.raises(ValueError):
        cam.capture(tmp_path)
    assert old.read_bytes() == b"prior"


def test_fc07_stuck_native_driver_killed_no_fallback_or_path_disclosure(tmp_path, monkeypatch):
    def timeout(cmd, **kwargs):
        assert config()["side"] not in str(cmd)
        assert 0 < kwargs["timeout"] < 20
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(cam.subprocess, "run", timeout)
    monkeypatch.setattr(cam, "_simulate", lambda *args: pytest.fail("simulated fallback"))
    report = cam.capture(tmp_path, config())
    assert not report["passed"] and not report["simulated"] and "超时" in report["issues"][0]
    assert "046d" not in json.dumps(report) and "Users" not in json.dumps(report)


def test_fc08_late_scan_retains_timing_failure_after_simulated_readback(tmp_path):
    report = cam.capture(tmp_path, scan_ns=time.monotonic_ns() - 1_100_000_000)
    assert report["passed"] and not report["timing_passed"] and report["timing_issues"]
    assert all(r["first_ms"] > 1000 and r["verified"] for r in report["streams"])


def test_fc09_dshow_device_pinned_and_bounded(monkeypatch):
    def check(name, **kwargs):
        assert name == "video=" + config()["top"] and kwargs["format"] == "dshow"
        assert kwargs["options"]["video_size"] == "1920x1080" and kwargs["options"]["framerate"] == "10"
        assert kwargs["timeout"][1] <= 2
        raise OSError

    monkeypatch.setattr(cam.av, "open", check)
    with pytest.raises(OSError):
        next(cam._direct(config(), "top"))


def fake_device(cfg, role):
    # A stationary scene with advancing camera timestamps is admissible.
    image = Image.new("RGB", (cfg["width"], cfg["height"]), "gray" if role == "side" else "teal")
    for i in range(20):
        f = av.VideoFrame.from_image(image)
        f.time_base = Fraction(1, 10_000_000)
        f.pts = 100_000_000 + i * 1_000_000
        yield f


@pytest.mark.parametrize(
    "fault", ["normal", "disconnect", "backwards", "resolution", "eof", "stall", "late", "drift"]
)
def test_fc10_injected_device_clock_and_side_failure(tmp_path, monkeypatch, fault):
    clock = threading.local()

    def source(cfg, role):
        for i, f in enumerate(fake_device(cfg, role)):
            clock.ms = i * 100
            if role == "side":
                if fault == "stall" and i >= 5:
                    clock.ms += 500
                if fault == "late":
                    clock.ms += 1100
                if fault == "drift":
                    f.pts += i * 200_000
            if role == "side" and i == 4:
                if fault == "disconnect":
                    raise OSError(cfg["side"])
                if fault == "backwards":
                    f.pts = 0
                if fault == "resolution":
                    f = av.VideoFrame(720, 480)
                if fault == "eof":
                    return
            yield f

    monkeypatch.setattr(cam, "_direct", source)
    monkeypatch.setattr(cam, "_elapsed", lambda _: clock.ms)
    cfg = config() | {"seconds": 2, "width": 1280, "height": 720}
    rows = cam._pair(tmp_path, cfg, "NORMAL", time.monotonic_ns())
    assert rows[0]["passed"], rows
    assert rows[1]["passed"] is (fault == "normal"), rows
    assert "046d" not in json.dumps(rows)
    if fault in {"stall", "late", "drift"}:
        assert rows[1]["timing_issues"] and rows[1]["verified"]


@pytest.mark.parametrize("body", [b"bad", b"{}", b"[{},{}]"])
def test_fc11_incomplete_worker_output_fails_closed(tmp_path, monkeypatch, body):
    monkeypatch.setattr(cam.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout=body))
    report = cam.capture(tmp_path, config())
    assert not report["passed"] and not report["simulated"] and report["issues"]


def test_fc12_file_change_during_redecode_rejected(tmp_path, monkeypatch):
    actual = cam._sha
    calls = 0

    def changed(path):
        nonlocal calls
        calls += 1
        return actual(path) if calls == 1 else "0" * 64

    monkeypatch.setattr(cam, "_sha", changed)
    cfg = config() | {"seconds": 2, "width": 1280, "height": 720}
    row = cam._view(tmp_path, "side", cfg, time.monotonic_ns(), fake_device(cfg, "side"), None)
    assert calls == 2 and not row["verified"] and not row["passed"]


def test_fc13_preload_real_process_without_any_device_request():
    # No configuration, device identifier, folder, or capture command is sent.
    with cam.preload() as worker:
        assert worker.proc.poll() is None
    assert worker.proc.poll() is not None


@pytest.fixture
def ipc(monkeypatch):
    class Child:
        returncode = None
        stdout = io.BytesIO(b"FIELD_CAMERA_READY\n")
        requests = []
        stall = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            assert self.returncode is not None

        def kill(self):
            self.returncode = 1

        def poll(self):
            return self.returncode

        def communicate(self, input=None, timeout=None):
            if input is None:
                assert self.returncode == 1
                return b"", None
            assert timeout == 15
            self.requests.append(json.loads(input))
            if self.stall:
                raise subprocess.TimeoutExpired("mock", timeout)
            self.returncode = 0
            return json.dumps(
                [
                    dict(
                        role=role,
                        file=role + ".ts",
                        verified=False,
                        passed=False,
                        received_ms=None,
                        first_ms=None,
                        issues=["DISCONNECTED"],
                        timing_issues=[],
                    )
                    for role in ("top", "side")
                ]
            ).encode(), None

    child = Child()

    def start(cmd, **kwargs):
        assert "046d" not in str(cmd) and cmd[-1] == "--preload"
        return child

    monkeypatch.setattr(cam.subprocess, "Popen", start)
    return child


def test_fc14_preloaded_worker_transmits_exact_scan_once(tmp_path, ipc):
    with cam.preload() as worker:
        assert not ipc.requests
        scan = time.monotonic_ns()
        report = cam.capture(tmp_path, config(), scan_ns=scan, worker=worker)
        assert not report["passed"] and not report["simulated"]
        assert len(report["streams"]) == 2
        assert ipc.requests == [[str(tmp_path.resolve()), config(), scan]]
        again = cam.capture(tmp_path, config(), scan_ns=scan, worker=worker)
        assert not again["passed"] and not again["streams"] and len(ipc.requests) == 1


def test_fc15_calibration_abort_and_trigger_validation_do_not_open_devices(tmp_path, ipc):
    with pytest.raises(InterruptedError), cam.preload() as worker:
        with pytest.raises(ValueError):
            cam.capture(tmp_path, config(), worker=worker)
        with pytest.raises(ValueError):
            cam.capture(tmp_path, scan_ns=time.monotonic_ns(), worker=worker)
        raise InterruptedError
    assert ipc.returncode == 1 and not ipc.requests


def test_fc16_preload_bad_handshake_does_not_wait_for_trigger(ipc):
    ipc.stdout = io.BytesIO(b"NO\n")
    with pytest.raises(RuntimeError), cam.preload():
        pytest.fail("premature arm")
    assert ipc.returncode == 1 and not ipc.requests


def test_fc17_preloaded_worker_timeout_stops_capture(tmp_path, ipc):
    ipc.stall = True
    with cam.preload() as worker:
        report = cam.capture(tmp_path, config(), scan_ns=time.monotonic_ns(), worker=worker)
        assert not report["passed"] and "超时" in report["issues"][0]
        assert ipc.returncode == 1


def test_fc18_arm_timeout_also_closes_ipc(ipc, monkeypatch):
    unblock = threading.Event()

    def wait_for_exit(_):
        unblock.wait(2)
        return b""

    def kill():
        ipc.returncode = 1
        unblock.set()

    ipc.stdout = SimpleNamespace(readline=wait_for_exit)
    ipc.kill = kill
    monkeypatch.setattr(cam, "_STARTUP_SECONDS", 0.01)
    with pytest.raises(RuntimeError, match="CAMERA_PRELOAD_FAILED"), cam.preload():
        pytest.fail("premature arm")
    assert unblock.is_set() and not ipc.requests


def test_fc19_startup_error_hides_local_details(monkeypatch):
    def failed(*args, **kwargs):
        raise OSError("local private information")

    monkeypatch.setattr(cam.subprocess, "Popen", failed)
    with pytest.raises(RuntimeError, match="^CAMERA_PRELOAD_FAILED$"), cam.preload():
        pytest.fail("premature arm")


@pytest.mark.parametrize("modern", [True, False])
def test_fc20_list_only_supported_unique_directshow_video(monkeypatch, modern):
    cfg = config()
    lines = [
        '"front" (video)'
        if modern
        else "DirectShow video devices (some may be both video and audio devices)",
        'Alternative name "' + cfg["top"] + '"',
        'Alternative name "' + cfg["top"] + '"',
        'Alternative name "http://invalid"',
        '"microphone" (audio)' if modern else "DirectShow audio devices",
        'Alternative name "' + cfg["side"] + '"',
    ]

    def sample(cmd, **kw):
        assert cmd[1:] == ["-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"]
        assert kw["timeout"] <= 12 and kw["stdin"] == subprocess.DEVNULL
        return SimpleNamespace(stderr="".join("[dshow @ 0000]  " + x + "\n" for x in lines).encode())

    monkeypatch.setenv("P1_FFPROBE", "local-dummy")
    monkeypatch.setattr(cam.subprocess, "run", sample)
    assert cam.list_devices() == [cfg["top"]]


@pytest.mark.parametrize("hang", [True, False])
def test_fc21_inventory_does_not_expose_driver_details(monkeypatch, hang):
    def fail(*args, **kwargs):
        if hang:
            raise subprocess.TimeoutExpired("private-data", 12)
        return SimpleNamespace(stderr=b"private-data")

    monkeypatch.setenv("P1_FFPROBE", "local-dummy")
    monkeypatch.setattr(cam.subprocess, "run", fail)
    with pytest.raises(RuntimeError, match="^CAMERA_INVENTORY$"):
        cam.list_devices()

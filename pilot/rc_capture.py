"""RC-02 test parcel capture with a scan-triggered, bounded USB/DirectShow path.

The service owns the writer and hardware locks. Capture never starts a business transaction.
"""

import hashlib
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime

import av
import rfc8785

from core.common import digest, now, utc
from pilot import field_camera as video
from pilot import field_record as record
from pilot import field_serial as wire
from pilot import rc_capture_serial as serial_io
from pilot.devices import LIMIT_G
from pilot.field_record import HEX, require
from pilot.live_lane_source import SOURCE_FIELDS
from pilot.ports import LIGHTS, PACKAGES, REFERENCES, VIEWS

STATION = "RC-02"
TRACKING = serial_io.TRACKING
GROSS = serial_io.GROSS
SCENARIOS = serial_io.SCENARIOS
VISUALS = video.SCENARIOS


def profile(serial=None, cameras=None):
    """Choose one hardware mode. A missing device group is never replaced by a fixture."""
    require((serial is None) == (cameras is None), "INCOMPLETE_CONFIG")
    if serial is not None:
        wire.validate_config(serial)
        cameras = video.validate_config(cameras)
    return digest(dict(station=STATION, serial=serial, cameras=cameras, tracking=TRACKING, gross_g=GROSS))


def _input_scope(report):
    require(
        report["format"] == "return-attempt/1"
        and report["station"] == STATION
        and report["simulated"] is True
        and report["production_open"] is report["field_signed"] is False
        and type(report["serial_simulated"]) is bool
        and report["serial_simulated"] is report["camera_simulated"]
        and report["package"] in PACKAGES
        and report["light"] in LIGHTS
        and report["fault"] in SCENARIOS
        and report["visual"] in VISUALS
        and HEX.fullmatch(report["attempt"] * 2)
        and HEX.fullmatch(report["profile_sha256"])
        and report["started"].endswith("Z"),
        "INPUT_SCOPE",
    )
    datetime.fromisoformat(report["started"])
    if report["serial_simulated"]:
        require(report["profile_sha256"] == profile(), "PROFILE_MISMATCH")
    else:
        require(report["profile_sha256"] != profile(), "PROFILE_MISMATCH")
        require(report["fault"] == report["visual"] == "NORMAL", "SIMULATION_ONLY")


def _safe(folder):
    require(
        folder.is_dir()
        and not any(p.is_symlink() or p.is_junction() for p in (folder, *folder.absolute().parents)),
        "UNSAFE_PATH",
    )


def _scan_row(report):
    return dict(attempt=report["attempt"], at=report["scan_at"], station=STATION, tracking=TRACKING)


def _token(attempt):
    return int(hashlib.sha256(attempt.encode("ascii")).hexdigest()[:6], 16)


def _fixtures(directory, attempt, scenario, origin, prepared=None):
    if prepared is not None:
        return video._pair(directory, None, scenario, origin, prepared=prepared)
    barrier = threading.Barrier(2, timeout=4)
    token = _token(attempt) << 4

    def worker(index, role):
        barrier.wait()
        tag = token | 8 | (index + 1)
        source = video._simulate(video.SIM, tag, scenario if role == "top" else "NORMAL")
        return video._view(directory, role, video.SIM, origin, source, tag)

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="rc-view") as pool:
        jobs = [pool.submit(worker, i, role) for i, role in enumerate(VIEWS)]
        return [job.result() for job in jobs]


def _capture(directory, config, scenario, origin, attempt, worker, prepared=None):
    simulated = config is None
    issues: list[str] = []
    rows: list[dict] = []
    try:
        require(type(origin) is int and 0 < origin <= time.monotonic_ns(), "SCAN_TIME")
        video._prepare(directory)
        cfg = video.SIM if simulated else config
        if (
            shutil.disk_usage(directory).free
            < video.CONFIG["minimum_free_bytes"] + cfg["seconds"] * 4_000_000
        ):
            issues.append("DISK_LOW")
        elif simulated:
            rows = _fixtures(directory, attempt, scenario, origin, prepared)
        else:
            rows = video._isolate(directory, config, origin, worker)
            for role, row in zip(VIEWS, rows, strict=True):
                expected = hashlib.sha256(config[role].lower().encode("ascii")).hexdigest()
                if row.get("device_sha256") != expected:
                    issues.append("WRONG_DEVICE")
    except subprocess.TimeoutExpired:
        issues.append("CAMERA_TIMEOUT")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, threading.BrokenBarrierError):
        issues.append("CAMERA_IO")
    for row in rows:
        issues.extend(f"{video._LABELS[row['role']]} · {msg}" for msg in row["issues"])
    timing = [f"{video._LABELS[r['role']]} · {msg}" for r in rows for msg in r["timing_issues"]]
    if len(rows) == 2 and all(r["received_ms"] is not None for r in rows):
        if abs(rows[0]["received_ms"] - rows[1]["received_ms"]) > video.OFFSET_LIMIT:
            timing.append("CAMERA_OFFSET")
    passed = len(rows) == 2 and not timing and not issues and all(r["passed"] for r in rows)
    return dict(
        station=STATION,
        simulated=simulated,
        scenario=scenario,
        timing_origin="scan",
        timing_passed=len(rows) == 2 and all(r["verified"] for r in rows) and not timing,
        timing_issues=timing,
        passed=passed,
        production_open=False,
        field_signed=False,
        issues=issues,
        streams=rows,
    )


def _serial_ok(data, simulated):
    if not data or data["passed"] is not True or data["issues"]:
        return False
    rows = [*data["calibration"], data["parcel"]]
    expected = [(g, loc) for g in REFERENCES for loc in ("中心", "偏载")] + [(GROSS, "包裹")]
    return (
        data["simulated"] is simulated
        and data["production_open"] is data["field_signed"] is False
        and data["tracking"] == TRACKING
        and data["failed_step"] is None
        and [(r["reference_g"], r["position"]) for r in rows] == expected
        and type(data["locked_g"]) is int
        and data["locked_g"] == rows[-1]["locked_g"]
        and all(wire.trace_ok(row, data["protocol"]) and abs(row["error_g"]) <= LIMIT_G for row in rows)
    )


def _camera_ok(data, simulated):
    if not data or data["passed"] is not True or data["issues"] or data["timing_issues"]:
        return False
    streams = data["streams"]
    return (
        data["station"] == STATION
        and data["simulated"] is simulated
        and data["production_open"] is data["field_signed"] is False
        and data["timing_origin"] == "scan"
        and data["timing_passed"] is True
        and [r["role"] for r in streams] == list(VIEWS)
        and len({r["sha256"] for r in streams}) == 2
        and (
            simulated
            or (
                all(HEX.fullmatch(r["device_sha256"]) for r in streams)
                and len({r["device_sha256"] for r in streams}) == 2
            )
        )
        and abs(streams[0]["received_ms"] - streams[1]["received_ms"]) <= video.OFFSET_LIMIT
        and len({(r["width"], r["height"], r["fps"], r["seconds"]) for r in streams}) == 1
        and all(
            r["passed"] is r["verified"] is True
            and not r["issues"]
            and not r["timing_issues"]
            and r["file"] == r["role"] + ".ts"
            and HEX.fullmatch(r["sha256"])
            and all(
                type(r[k]) is int
                for k in (
                    "width",
                    "height",
                    "fps",
                    "seconds",
                    "frames",
                    "bytes",
                    "received_ms",
                    "first_ms",
                    "last_received_ms",
                    "flush_ms",
                    "max_gap_ms",
                    "max_read_ms",
                    "actual_fps_x100",
                )
            )
            and (r["width"], r["height"]) in ((1920, 1080), (1280, 720))
            and r["fps"] in (10, 15, 25, 30)
            and 2 <= r["seconds"] <= 30
            and 0 < r["bytes"] <= 256 * 1024**2
            and r["frames"] == r["fps"] * r["seconds"]
            and 0 <= r["received_ms"] <= r["first_ms"] <= video.FIRST_LIMIT
            and r["first_ms"] <= r["flush_ms"]
            and r["received_ms"] < r["last_received_ms"] <= min(32000, r["flush_ms"])
            and 0 < r["max_gap_ms"] * r["fps"] <= 1700
            and 0 < r["max_read_ms"] <= 400
            and r["actual_fps_x100"] >= 90 * r["fps"]
            for r in streams
        )
    )


def _gate(report):
    issues = []
    if not _serial_ok(report["serial"], report["serial_simulated"]):
        issues.append("SERIAL_CHECK")
    camera = report["camera"]
    if not _camera_ok(camera, report["camera_simulated"]):
        issues.append("CAMERA_CHECK" if camera else "NOT_RECORDED")
    if not issues:
        lock = report["serial"]["parcel"]["scan_to_lock_ms"]
        if not all(r["received_ms"] <= lock <= r["last_received_ms"] for r in camera["streams"]):
            issues.append("WEIGHT_OUTSIDE_VIDEO")
    return issues


def validate(folder, report):
    """Reconcile the independently saved scan, measurements and both fixed stream names."""
    _safe(folder)
    _input_scope(report)
    require(
        report["scanned"] is True
        and not report["issues"]
        and report["scan_at"].endswith("Z")
        and datetime.fromisoformat(report["scan_at"]) >= datetime.fromisoformat(report["started"])
        and report["visual"] == report["fault"] == report["camera"]["scenario"] == "NORMAL"
        and not _gate(report),
        "INPUT_SCOPE",
    )
    scan = folder / "scan.json"
    require(
        record.read_file(scan, 1024) == rfc8785.dumps(_scan_row(report)) and scan.stat().st_nlink == 1,
        "SCAN_MISMATCH",
    )
    streams = report["camera"]["streams"]
    require(
        record.file_index(folder) == report["files"] == {v["file"]: v["sha256"] for v in streams},
        "CLIP_DIGEST",
    )
    for i, stream in enumerate(streams):
        path = folder / "clips" / stream["file"]
        require(path.stat().st_size == stream["bytes"] and path.stat().st_nlink == 1, "CLIP_SIZE")
        # The service replays the complete timelines. Stop a mismatched simulated
        # pair here before the temporary database can receive either stream.
        if report["camera_simulated"]:
            with av.open(path, format="mpegts") as media:
                frame = next(media.decode(video=0), None)
                tag = (_token(report["attempt"]) << 4) | 8 | (i + 1)
                require(frame is not None and video._marker(frame.to_image()) == (tag, 0, 0), "CLIP_MARKER")
    return digest({k: report[k] for k in SOURCE_FIELDS})


def sample(report, folder, serial=None, cameras=None, prompt=None, *, cancelled=None):
    """Fill the mutable report and retain partial bytes on ordinary equipment failures."""
    _safe(folder)
    _input_scope(report)
    serial, cameras = deepcopy(serial), deepcopy(cameras)
    require(
        report["profile_sha256"] == profile(serial, cameras)
        and report["serial_simulated"] is (serial is None),
        "PROFILE_MISMATCH",
    )
    require(not report["issues"] and not any(folder.iterdir()), "NOT_EMPTY")
    report.update(scanned=False, scan_at=None, serial=None, camera=None, files={})
    issues = report["issues"]

    def stopped():
        return cancelled is not None and cancelled()

    def confirm(text):
        if stopped():
            return False
        if text is None:  # Child's last readiness check before opening COM handles.
            return True
        try:
            return prompt(text) is True and not stopped()
        except (EOFError, KeyboardInterrupt):
            return False

    if stopped():
        issues.append("STOP_REQUESTED")
        return
    if serial is not None:
        cameras = video.validate_config(cameras)
        require(os.name == "nt" and callable(prompt), "OPERATOR_REQUIRED")
        if (
            confirm(
                f"确认 RC-02 已停单，镜头内无人员或买家信息，允许双路录像和本机留存。"
                f"准备 {TRACKING} 测试退件，毛重 {GROSS} 克，以及 500、2280、4800 克参考件。"
                f"扫码后录像 {cameras['seconds']} 秒，请在两路录像结束前完成锁重。确认后按回车。"
            )
            is not True
        ):
            issues.append("STOP_REQUESTED" if stopped() else "OPERATOR_CANCELLED")
            return
    job = None
    try:
        with (
            video.preload() if cameras is not None else nullcontext() as worker,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            if stopped():
                return

            prepared = (
                video.prepare_pair((_token(report["attempt"]) << 4) | 8)
                if serial is None and cameras is None and report["visual"] == "NORMAL"
                else None
            )

            def capture_if_running(tick):
                if stopped():
                    return None
                return _capture(
                    folder / "clips", cameras, report["visual"], tick, report["attempt"], worker, prepared
                )

            def trigger(tick):
                nonlocal job
                if job is not None:
                    return False
                report["scan_at"] = utc(now())
                record.store(folder / "scan.json", _scan_row(report))
                report["scanned"] = True
                # A valid label may arrive after stop was requested. Keep
                # its custody record for review but do not arm the cameras.
                if stopped():
                    return False
                job = pool.submit(capture_if_running, tick)
                return True

            report["serial"] = serial_io.run(serial, report["fault"], confirm, trigger)
            if job is not None:
                report["camera"] = job.result()
    except (EOFError, KeyboardInterrupt):
        issues.append("OPERATOR_CANCELLED")
    except (OSError, RuntimeError, subprocess.SubprocessError):
        issues.append("CAMERA_IO" if serial is not None and not report["serial"] else "LOCAL_IO")
    finally:
        report["files"] = record.file_index(folder)
        if stopped():
            issues.insert(0, "STOP_REQUESTED")
    issues.extend(_gate(report))
    for key in ("serial", "camera"):
        if report[key]:
            issues.extend(report[key]["issues"])
    if report["camera"]:
        issues.extend(report["camera"]["timing_issues"])
    if not issues and report["files"] != {s["file"]: s["sha256"] for s in report["camera"]["streams"]}:
        issues.append("CLIP_MISMATCH")

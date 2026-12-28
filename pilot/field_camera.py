"""ST-03 dual-view field trial. A real USB pair must be selected explicitly in local configuration."""

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from fractions import Fraction
from itertools import islice
from pathlib import Path

import av

from edge.devices.control import CONFIG
from pilot.ports import VIEWS
from pilot.rig_video import FIRST_LIMIT, OFFSET_LIMIT, _frame, _marker, _sha
from pilot.rig_video import SCENARIOS as VIDEO_SCENARIOS

SCENARIOS = (*VIDEO_SCENARIOS, "OCCLUDED")
DEFAULTS = dict(width=1920, height=1080, seconds=5, fps=10)
SIM = dict(DEFAULTS, seconds=2)
# FFmpeg's DirectShow "Alternative name". Never pass a URL, display name,
# numeric camera index, or an additional audio/video selector to the demuxer.
_USB = re.compile(
    re.escape("@device_pnp_\\\\?\\usb#")
    + r"vid_([0-9a-f]{4})&pid_([0-9a-f]{4})(?:&mi_[0-9a-f]{2})?#"
    + r"([a-z0-9&._-]{1,128})#\{[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\}(?:\\global)?",
    re.IGNORECASE | re.ASCII,
)
_MS = Fraction(1, 1000)
_LABELS = {"top": "俯拍主路", "side": "侧拍"}


def list_devices():
    """Explicit local inventory. Only select supported USB video monikers, never audio or URLs."""
    local = Path(__file__).resolve().parents[1] / "node_modules/@ffprobe-installer/win32-x64/ffprobe.exe"
    probe = os.environ.get("P1_FFPROBE") or (str(local) if local.is_file() else None)
    if os.name != "nt" or not probe:
        raise RuntimeError("DIRECTSHOW_REQUIRED")
    try:
        # The list-only DirectShow input exits before opening the dummy source, often with code 1.
        scan = subprocess.run(
            [probe, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=12,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        raise RuntimeError("CAMERA_INVENTORY") from exc
    found: dict[str, str] = {}
    in_video = None
    for line in scan.stderr.decode("utf8", errors="replace").splitlines():
        if not line.lstrip().startswith("[dshow "):
            continue
        if "DirectShow video devices" in line or line.rstrip().endswith("(video)"):
            in_video = True
        elif "DirectShow audio devices" in line or line.rstrip().endswith("(audio)"):
            in_video = False
        if in_video:
            match = re.search(r'Alternative name\s+"([^"]{1,500})"\s*$', line)
            if match and _USB.fullmatch(match[1]):
                found[match[1].lower()] = match[1]
    if in_video is None:
        raise RuntimeError("CAMERA_INVENTORY")
    return list(found.values())


def validate_config(config: dict) -> dict:
    """Validate both DirectShow monikers before opening either handle."""
    if type(config) is not dict or set(config) - DEFAULTS.keys() - set(VIEWS):
        raise ValueError("INVALID_CAMERA_CONFIG")
    devices = set()
    for role in VIEWS:
        name = config.get(role)
        match = _USB.fullmatch(name) if isinstance(name, str) else None
        if not match or match[1] == "0000":
            raise ValueError("USB_CAMERA_ID_REQUIRED")
        devices.add(tuple(s.lower() for s in match.groups()))
    if len(devices) != 2:
        raise ValueError("DUPLICATE_USB_CAMERA")
    cfg = DEFAULTS | config
    if (
        any(type(cfg[k]) is not int for k in DEFAULTS)
        or (cfg["width"], cfg["height"]) not in ((1920, 1080), (1280, 720))
        or cfg["fps"] not in (10, 15, 25, 30)
        or not 2 <= cfg["seconds"] <= 30
    ):
        raise ValueError("INVALID_CAMERA_PROFILE")
    return cfg


def _elapsed(scan_ns):
    return (time.monotonic_ns() - scan_ns + 999_999) // 1_000_000


def _direct(cfg, role):
    with av.open(
        "video=" + cfg[role],
        format="dshow",
        options={
            "video_size": f"{cfg['width']}x{cfg['height']}",
            "framerate": str(cfg["fps"]),
            "probesize": "32768",
            "analyzeduration": "1",
            "rtbufsize": "32M",
        },
        timeout=(3.0, 1.5),
    ) as source:
        if len(source.streams.video) != 1 or source.streams.audio:
            raise ValueError("UNEXPECTED_STREAM")
        source.streams.video[0].cctx.thread_count = 1
        yield from source.decode(video=0)


def prepare_pair(token=None):
    """Produce the two short simulated inputs before a scan, never the recording.

    Rendering 40 full-HD RGB scenes while capturing creates artificial read stalls
    on small machines. Keep at most one two-second YUV pair per active station.
    Encoding, disk flush, actual timing and verification all remain after the scan.
    """
    if token is None:
        token = secrets.randbits(24) << 4
    pair = {}
    for index, role in enumerate(VIEWS):
        tag = token | (index + 1)
        pair[role] = (tag, [
            av.VideoFrame.from_image(_frame(tag, seq, 0)).reformat(format="yuv420p")
            for seq in range(SIM["fps"] * SIM["seconds"])
        ])
    return pair


def _play(frames):
    start = time.monotonic_ns()
    for seq, frame in enumerate(frames):
        delay = start + seq * 100_000_000 - time.monotonic_ns()
        if delay > 0:
            time.sleep(delay / 1e9)
        frame.time_base = _MS
        frame.pts = seq * 100
        yield frame


def _simulate(cfg, tag, scenario):
    start = time.monotonic_ns()
    for seq in range(cfg["fps"] * cfg["seconds"]):
        delay = start + seq * 100_000_000 - time.monotonic_ns()
        if delay > 0:
            time.sleep(delay / 1e9)
        if scenario == "FRAME_GAP" and seq == 6:
            continue
        token = tag ^ 4 if scenario == "FOREIGN_FRAME" and seq == 6 else tag
        im = _frame(token, seq, 350 if scenario == "CLOCK_SKEW" else 0)
        if scenario == "OCCLUDED" and seq == 6:
            im.paste("black", (0, 0, *im.size))
        frame = av.VideoFrame.from_image(im)
        frame.time_base = _MS
        frame.pts = seq * 100
        yield frame


def _new_stream(out, cfg):
    stream = out.add_stream("libx264", rate=cfg["fps"])
    codec = stream.codec_context
    codec.width, codec.height = cfg["width"], cfg["height"]
    codec.pix_fmt = "yuv420p"
    codec.thread_count = 1
    codec.time_base = _MS
    codec.options = {
        "preset": "ultrafast",
        "tune": "zerolatency",
        "x264-params": f"keyint={cfg['fps']}:scenecut=0:bframes=0:vbv-maxrate=12000:vbv-bufsize=12000",
    }
    codec.open()
    return stream


def _record(path, source, cfg, origin, row):
    stamps: list[int] = []
    base = previous = None
    limit = cfg["fps"] * cfg["seconds"]
    with path.open("xb") as disk:
        with av.open(
            disk, "w", format="mpegts", options={"flush_packets": "1", "mpegts_copyts": "1"}
        ) as out:
            stream = _new_stream(out, cfg)
            for f in islice(source, limit):
                now = _elapsed(origin)
                if (f.width, f.height) != (cfg["width"], cfg["height"]) or f.pts is None or not f.time_base:
                    raise ValueError("SOURCE_FRAME")
                pts = f.pts * f.time_base
                if base is None:
                    base = pts
                    row["received_ms"] = now
                ms = round((pts - base) * 1000)
                if previous is not None:
                    if ms <= stamps[-1]:
                        raise ValueError("CLOCK_RESET")
                    row["max_gap_ms"] = max(row["max_gap_ms"], ms - stamps[-1])
                    row["max_read_ms"] = max(row["max_read_ms"], now - previous)
                previous = now
                row["last_received_ms"] = now
                stamps.append(ms)
                # Preserve the camera's relative timing independently of the host read clock.
                f.time_base = _MS
                f.pts = ms
                f.pict_type = 0
                for packet in stream.encode(f):
                    out.mux(packet)
                    if row["first_ms"] is None:
                        disk.flush()
                        if disk.tell() > 0:
                            row["first_ms"] = _elapsed(origin)
            for packet in stream.encode(None):
                out.mux(packet)
        disk.flush()
        os.fsync(disk.fileno())
    row["flush_ms"] = _elapsed(origin)
    row["bytes"] = path.stat().st_size
    row["sha256"] = _sha(path)
    if previous is not None and len(stamps) > 1:
        row["actual_fps_x100"] = round((len(stamps) - 1) * 100000 / max(1, previous - row["received_ms"]))
    return stamps


def _verify(path, row, stamps, tag):
    """Read the closed clip, requiring a decodable first frame and matching PTS on every frame."""
    with av.open(path, format="mpegts") as source:
        if len(source.streams) != 1 or source.streams.video[0].cctx.name != "h264":
            raise ValueError("BAD_CODEC")
        source.streams.video[0].cctx.thread_count = 1
        for i, f in enumerate(source.decode(video=0)):
            if (
                (i == 0 and not f.key_frame)
                or (f.width, f.height) != (row["width"], row["height"])
                or f.pts is None
                or not f.time_base
                or i >= len(stamps)
                or round(f.pts * f.time_base * 1000) != stamps[i]
            ):
                raise ValueError("BAD_CLIP")
            row["frames"] += 1
            if tag is not None:
                token, seq, marker_ms = _marker(f.to_image())
                if token != tag or seq * 100 != stamps[i]:
                    row["issues"].append("混入其他包裹或机位画面")
                if abs(marker_ms - stamps[i]) > OFFSET_LIMIT:
                    row["issues"].append("可见标记与帧时间偏差超过 200 毫秒")
            # Detect gross exposure loss. Static content alone is not a lost stream.
            lo, hi = f.reformat(width=64, height=36, format="gray").to_image().getextrema()[0]
            if hi < 15 or lo > 240:
                row["issues"].append("画面疑似遮挡或过曝，请检查取景")
    if not stamps or row["frames"] != len(stamps) or _sha(path) != row["sha256"]:
        raise ValueError("READBACK_MISMATCH")
    row["verified"] = True


def _view(root, role, cfg, origin, source, tag):
    path = root / (role + ".ts")
    row = dict(
        role=role,
        file=path.name,
        width=cfg["width"],
        height=cfg["height"],
        fps=cfg["fps"],
        seconds=cfg["seconds"],
        actual_fps_x100=0,
        frames=0,
        bytes=0,
        sha256=None,
        received_ms=None,
        last_received_ms=None,
        first_ms=None,
        flush_ms=None,
        max_gap_ms=0,
        max_read_ms=0,
        verified=False,
        passed=False,
        timing_issues=[],
        issues=[],
    )
    if tag is None:
        row["device_sha256"] = hashlib.sha256(cfg[role].lower().encode("ascii")).hexdigest()
    issues = row["issues"]
    timing = row["timing_issues"]
    try:
        with closing(source):
            stamps = _record(path, source, cfg, origin, row)
        if row["first_ms"] is None:
            issues.append("未确认首帧写入")
        elif row["first_ms"] > FIRST_LIMIT:
            timing.append("1 秒内未写入首帧")
        if len(stamps) != cfg["fps"] * cfg["seconds"] or row["max_gap_ms"] * cfg["fps"] > 1700:
            issues.append("录像中断或缺帧")
        if row["max_read_ms"] > 400 or row["actual_fps_x100"] < 90 * cfg["fps"]:
            timing.append("取帧停顿或实际帧率不足")
        if stamps and abs(stamps[-1] - (row["last_received_ms"] - row["received_ms"])) > OFFSET_LIMIT:
            timing.append("相机时间与本机采集时长偏差超过 200 毫秒")
        _verify(path, row, stamps, tag)
    except (ValueError, RuntimeError, OSError, IndexError, av.error.FFmpegError):
        issues.append("设备读取、帧时间、写盘或回放校验异常")
    if tag is None:
        issues.extend(timing)
    row["issues"] = list(dict.fromkeys(issues))
    row["passed"] = row["verified"] and not issues
    return row


def _pair(root, config, scenario, origin, simulation=SIM, prepared=None):
    barrier = threading.Barrier(2, timeout=4)
    token = secrets.randbits(24) << 4

    def worker(index, role):
        barrier.wait()
        if config is not None:
            return _view(root, role, config, origin, _direct(config, role), None)
        if prepared is not None:
            tag, frames = prepared[role]
            return _view(root, role, simulation, origin, _play(frames), tag)
        tag = token | (index + 1)
        source = _simulate(simulation, tag, scenario if role == "top" else "NORMAL")
        return _view(root, role, simulation, origin, source, tag)

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="field-camera") as pool:
        jobs = [pool.submit(worker, i, role) for i, role in enumerate(VIEWS)]
        return [job.result() for job in jobs]


_COMMAND = [sys.executable, "-m", "pilot.field_camera", "--directshow-worker"]
_READY = b"FIELD_CAMERA_READY\n"
_STARTUP_SECONDS = 15


class _Preloaded:
    """One child, one trigger. The child gets no device information until that trigger."""

    def __init__(self, proc):
        self.proc = proc
        self.used = False
        self.lock = threading.Lock()

    def trigger(self, payload, timeout):
        with self.lock:
            if self.used or self.proc.poll() is not None:
                raise RuntimeError("CAMERA_NOT_ARMED")
            self.used = True
        try:
            output, _ = self.proc.communicate(input=payload, timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.communicate()
            raise
        except BaseException:
            if self.proc.poll() is None:
                self.proc.kill()
            raise
        if self.proc.returncode != 0:
            raise RuntimeError("CAMERA_WORKER_FAILED")
        return output


@contextmanager
def preload():
    """Load PyAV and DirectShow support before calibration. Never discover or open a camera here."""
    if os.name != "nt" or "dshow" not in av.formats_available:
        raise RuntimeError("NO_DIRECTSHOW")
    try:
        proc = subprocess.Popen(
            [*_COMMAND, "--preload"],
            cwd=Path(__file__).resolve().parents[1],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("CAMERA_PRELOAD_FAILED") from exc
    with proc:
        # Kill before joining the pipe reader so a hung import cannot delay calibration indefinitely.
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="camera-ready") as pool:
            try:
                if (
                    proc.stdout is None
                    or pool.submit(proc.stdout.readline, 64).result(_STARTUP_SECONDS) != _READY
                ):
                    raise RuntimeError("CAMERA_NOT_READY")
            except BaseException as exc:
                if proc.poll() is None:
                    proc.kill()
                if isinstance(exc, OSError):
                    raise RuntimeError("CAMERA_PRELOAD_FAILED") from exc
                raise
        try:
            yield _Preloaded(proc)
        finally:
            if proc.poll() is None:
                proc.kill()


def _isolate(root, cfg, origin, worker=None):
    # A hung device driver may ignore FFmpeg interruption, even during close.
    # Kill the entire camera worker on timeout. Never pass USB paths in argv.
    payload = json.dumps([str(root.resolve()), cfg, origin]).encode("ascii")
    if len(payload) > 4096:
        raise RuntimeError("CAMERA_PATH_TOO_LONG")
    if worker is None:
        output = subprocess.run(
            _COMMAND,
            cwd=Path(__file__).resolve().parents[1],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=cfg["seconds"] + 10,
            check=True,
        ).stdout
    else:
        output = worker.trigger(payload, cfg["seconds"] + 10)
    try:
        rows = json.loads(output)
    except ValueError as exc:
        raise RuntimeError("INVALID_CAMERA_RESULT") from exc
    if (
        not isinstance(rows, list)
        or len(rows) != 2
        or any(
            not isinstance(row, dict)
            or row.get("role") != role
            or row.get("file") != role + ".ts"
            or not isinstance(row.get("issues"), list)
            or not isinstance(row.get("timing_issues"), list)
            or type(row.get("passed")) is not bool
            or "received_ms" not in row
            or "first_ms" not in row
            or type(row.get("verified")) is not bool
            for row, role in zip(rows, VIEWS, strict=True)
        )
    ):
        raise RuntimeError("INVALID_CAMERA_RESULT")
    return rows


def _prepare(root):
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink() or root.is_junction() or any(root.iterdir()):
        raise ValueError("EMPTY_CAMERA_DIRECTORY_REQUIRED")


def capture(
    output: Path,
    config: dict | None = None,
    scenario: str = "NORMAL",
    *,
    scan_ns: int | None = None,
    worker: _Preloaded | None = None,
    simulated_seconds: int = 2,
    prepared: dict | None = None,
) -> dict:
    """Retain local test clips in a new or empty directory. No field authorization is issued."""
    now = time.monotonic_ns()
    if worker is not None and (config is None or scan_ns is None or not isinstance(worker, _Preloaded)):
        raise ValueError("PRELOAD_REQUIRES_SCAN")
    if scan_ns is not None and (type(scan_ns) is not int or not 0 < scan_ns <= now):
        raise ValueError("INVALID_SCAN_TIME")
    if scenario not in SCENARIOS or (config is not None and scenario != "NORMAL"):
        raise ValueError("INVALID_CAMERA_SCENARIO")
    origin = scan_ns if scan_ns is not None else now
    if type(simulated_seconds) is not int or simulated_seconds not in (2, 20):
        raise ValueError("INVALID_SIM_DURATION")
    if prepared is not None and (
        config is not None or scenario != "NORMAL" or simulated_seconds != 2 or scan_ns is None
    ):
        raise ValueError("INVALID_SIM_PAIR")
    cfg = dict(SIM, seconds=simulated_seconds) if config is None else validate_config(config)
    issues: list[str] = []
    rows: list[dict] = []
    try:
        _prepare(output)
        # Reserve headroom for both bounded-rate video streams and mux overhead.
        if shutil.disk_usage(output).free < CONFIG["minimum_free_bytes"] + cfg["seconds"] * 4_000_000:
            issues.append("双路录像空间不足")
        elif config is None:
            rows = _pair(output, None, scenario, origin, cfg, prepared)
        elif os.name != "nt" or "dshow" not in av.formats_available:
            issues.append("本机未提供 Windows DirectShow 采集支持")
        else:
            rows = _isolate(output, cfg, origin, worker)
    except subprocess.TimeoutExpired:
        issues.append("相机采集超时，已终止试录，请检查设备和未完成片段")
    except (subprocess.SubprocessError, OSError, RuntimeError):
        issues.append("相机进程或录像目录异常，请检查设备、权限和剩余空间")
    for row in rows:
        issues.extend(f"{_LABELS[row['role']]} · {msg}" for msg in row["issues"])
    timing = [f"{_LABELS[r['role']]} · {msg}" for r in rows for msg in r["timing_issues"]]
    if len(rows) == 2 and all(r["received_ms"] is not None for r in rows):
        if abs(rows[0]["received_ms"] - rows[1]["received_ms"]) > OFFSET_LIMIT:
            timing.append("两路首次取帧相差超过 200 毫秒")
            if config is not None:
                issues.append(timing[-1])
    return dict(
        station="ST-03",
        simulated=config is None,
        scenario=scenario,
        timing_origin="scan" if scan_ns is not None else "capture",
        timing_passed=len(rows) == 2
        and all(r["first_ms"] is not None and r["verified"] for r in rows)
        and not timing,
        timing_issues=timing,
        passed=not issues and len(rows) == 2 and all(r["passed"] for r in rows),
        production_open=False,
        field_signed=False,
        issues=issues,
        streams=rows,
    )


def _worker():
    if (
        sys.argv[1:] not in (["--directshow-worker"], ["--directshow-worker", "--preload"])
        or os.name != "nt"
        or "dshow" not in av.formats_available
    ):
        raise SystemExit(2)
    if sys.argv[-1] == "--preload":
        sys.stdout.buffer.write(_READY)
        sys.stdout.buffer.flush()
    data = sys.stdin.buffer.read(4097)
    if not 0 < len(data) <= 4096:
        raise SystemExit(2)
    folder, config, scan_ns = json.loads(data)
    if type(scan_ns) is not int or not 0 < scan_ns <= time.monotonic_ns():
        raise SystemExit(2)
    cfg = validate_config(config)
    root = Path(folder)
    _prepare(root)
    rows = _pair(root, cfg, "NORMAL", scan_ns)
    sys.stdout.buffer.write(json.dumps(rows, ensure_ascii=True, allow_nan=False).encode("ascii"))


if __name__ == "__main__":
    _worker()

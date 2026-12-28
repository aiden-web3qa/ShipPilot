"""Pre-shift camera and scale checks on isolated streams. Passing never grants station access."""

import json
import os
import shutil
import tempfile
import time
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path

import av

from edge.devices.control import CONFIG
from edge.devices.scanner import Scanner
from edge.media.capture import Clip
from edge.media.probe import inspect_clip
from edge.media.timeline import at, clock
from edge.scale.parser import Parser
from edge.scale.window import CFG, Window
from pilot.ports import (
    FRAMES,
    LIGHTS,
    PACKAGES,
    REFERENCES,
    ROLES,
    STEP_MS,
    VIEWS,
    Scene,
    Simulation,
    Source,
    kind,
)

SCENARIOS = (
    "NORMAL",
    "PORT_SWAP",
    "WRONG_DEVICE",
    "OCCLUDED",
    "FOREIGN_FRAME",
    "CAMERA_GAP",
    "SCALE_DRIFT",
    "SCALE_DISCONNECT",
    "SCAN_SPLIT",
)
# Simulation acceptance criteria, never a calibration certificate.
LIMIT_G = 2
DEADLINE_MS = 1000


def bind(station, devices):
    expected = CONFIG["stations"][station]
    if len(devices) != len(ROLES) or len({d.port for d in devices}) != len(ROLES):
        return {}
    resolved = {}
    for role in ROLES:
        matches = [d for d in devices if d.serial == expected[role] and d.kind == kind(role)]
        if len(matches) == 1:
            resolved[role] = matches[0]
    if len(set(d.serial for d in devices)) != len(ROLES):
        return {}
    return resolved


def input_trace(chunks):
    if not chunks or len(chunks) > 64:
        raise ValueError("INVALID_TRACE")
    prev = 0
    for event in chunks:
        if (
            type(event.at_ms) is not int
            or not prev <= event.at_ms <= 5000
            or (
                event.data is not None
                and (not isinstance(event.data, bytes) or not 1 <= len(event.data) <= 192)
            )
        ):
            raise ValueError("INVALID_EVENT")
        prev = event.at_ms
        yield event


def scan(chunks, expected):
    gun = Scanner()
    saved = []
    # Time the arrival of the last byte at the decoder, not a later UI transition.
    t0 = 0
    for event in input_trace(chunks):
        if event.data is None:
            gun.disconnect()
            raise ValueError("SCAN_DISCONNECT")
        t0 = time.perf_counter_ns()
        saved.extend(gun.feed(event.data))
    if saved != [expected] or gun.buffer:
        raise ValueError("SCAN_AMBIGUOUS")
    return t0


def weigh(chunks, grams, offset):
    parser = Parser()
    win = Window()
    rows = []
    errors = []
    locked = None
    sample_count = 0
    lock_ms = None
    first = None
    seen = set()
    epochs = 1
    for event in input_trace(chunks):
        if event.data is None:
            parser.reset()
            win.reset()
            epochs += 1
            errors.append("断线")
            continue
        for r in parser.feed(event.data):
            if r.seq is None or r.seq in seen:
                errors.append("报文序号异常")
            seen.add(r.seq)
            state = win.push(r, event.at_ms)
            if r.error or r.stable is not True:
                errors.append("无效或不稳定读数")
            if r.mg and first is None:
                first = event.at_ms
            if state == "LOCK":
                locked = win.lock
                lock_ms = event.at_ms - first if first is not None else None
                sample_count = len(win.window)
            rows.append(dict(t=event.at_ms, mg=r.mg, state=state, seq=r.seq, raw=r.raw))
    if not rows or rows[0]["state"] != "ZERO":
        errors.append("起始未归零")
    if not rows or rows[-1]["mg"] != 0:
        errors.append("移除后未回零")
    if (
        parser.buffer
        or len(rows) != CFG["samples"] + 2
        or [r["seq"] for r in rows] != list(range(len(rows)))
    ):
        errors.append("样本不完整")
    if locked is None:
        errors.append("没有完整稳定窗口")
    bias = None if locked is None else locked / 1000 - grams
    if bias is not None and abs(bias) > LIMIT_G:
        errors.append("锁重偏差超限")
    return dict(
        reference_g=grams,
        position="偏载" if offset else "居中",
        locked_g=locked / 1000 if locked is not None else None,
        bias_g=bias,
        lock_ms=lock_ms,
        zero_before=bool(rows and rows[0]["state"] == "ZERO"),
        zero_after=bool(rows and rows[-1]["mg"] == 0),
        samples=sample_count,
        epochs=epochs,
        issues=list(dict.fromkeys(errors)),
        trace=rows,
    )


def replay(path, case, view):
    issues = []
    digest = sha256(path.read_bytes()).hexdigest()
    try:
        meta = inspect_clip(path, case.label)
    except ValueError as exc:
        reason = "混入相邻包裹画面" if str(exc) == "foreign frame" else "原片起点或时间戳异常"
        return dict(issues=[reason], frames=None, sha256=digest, gaps=[], first_decoded=False)
    if meta["frames"] != FRAMES:
        issues.append("帧数不符")
    gaps = []
    prev = None
    max_gap = 0
    first = None
    with av.open(str(path), "r", format="mpegts") as source:
        source.streams.video[0].cctx.thread_count = 1
        for frame in source.decode(video=0):
            if first is None:
                first = clock(
                    view, 0, pts=frame.pts, num=frame.time_base.numerator, den=frame.time_base.denominator
                )
            tick = at(first, frame.pts)
            if prev is not None:
                gap = tick - prev
                max_gap = max(max_gap, gap)
                if gap > STEP_MS:
                    gaps.append([prev + STEP_MS, tick])
                if gap != STEP_MS:
                    issues.append("画面间隔异常")
            prev = tick
            im = frame.to_image()
            values = [
                im.crop((190 + k * 12, 94, 191 + k * 12, 95)).convert("RGB").tobytes()[0] for k in range(8)
            ]
            if max(values) - min(values) < 110:
                issues.append("封签遮挡或反差不足")
            elif sum(1 << k for k, v in enumerate(values) if v > 115) != case.marker(view):
                issues.append("机位或包裹标记不符")
    return dict(
        sha256=digest,
        first_pts=meta["first_pts"],
        last_pts=meta["last_pts"],
        clock=first,
        frames=meta["frames"],
        first_decoded=True,
        bytes=meta["size_bytes"],
        max_gap_ms=max_gap,
        gaps=gaps,
        issues=list(dict.fromkeys(issues)),
    )


def elapsed(t0):
    return round((time.perf_counter_ns() - t0) / 1000000, 3)


def shoot(folder, ports, source, case):
    t0 = scan(source.scan(ports["scanner"], case), case.code)
    starts = {}
    issues = []
    with ExitStack() as stack:
        clips = {v: stack.enter_context(Clip(folder / f"{case.index}-{v}.ts", v, live=True)) for v in VIEWS}
        for n in range(FRAMES):
            for v, clip in clips.items():
                im = source.picture(ports[v], case, n)
                if im is None:
                    continue
                if im.size != (320, 180) or im.mode != "RGB":
                    raise ValueError("INVALID_FRAME")
                clip.write(im, n * STEP_MS)
                if v not in starts:
                    starts[v] = elapsed(t0)
                    if n:
                        issues.append("首帧缺失")
    for clip in clips.values():
        with clip.path.open("r+b") as f:
            os.fsync(f.fileno())
    flushed = elapsed(t0)
    top = starts.get("top")
    if top is None or top > DEADLINE_MS:
        issues.append("主路未在 1 秒内开录")
    results = {}
    for view in VIEWS:
        if view not in starts:
            issues.append("缺少试录")
            continue
        result = replay(clips[view].path, case, view)
        results[view] = result
        issues.extend(result["issues"])
    return dict(
        package=case.package,
        light=case.light,
        first_ms=top,
        flush_ms=flushed,
        streams=results,
        issues=list(dict.fromkeys(issues)),
        retake_required=bool(issues),
    )


def check(station: str, source: Source, folder: Path) -> dict:
    """A new per-check scratch directory supplied by run() contains only these test recordings."""
    if station not in CONFIG["stations"]:
        raise ValueError("STATION")
    expected = CONFIG["stations"][station]
    ports = bind(station, source.enumerate())
    mapping = {
        r: dict(serial=serial, port=ports[r].port if r in ports else None) for r, serial in expected.items()
    }
    video_issues = []
    serial_issues = []
    weights = []
    trials = []
    if "scale" not in ports:
        serial_issues.append("秤序列号或接口重复，核对本台秤")
    else:
        for grams in REFERENCES:
            for offset in (False, True):
                try:
                    reading = weigh(source.weigh(ports["scale"], grams, offset), grams, offset)
                    weights.append(reading)
                    if reading["issues"]:
                        serial_issues.append(
                            f"{grams} g {reading['position']}，" + "、".join(reading["issues"])
                        )
                except (ValueError, OSError):
                    serial_issues.append("秤报文输入失败，请核查协议和传输")
    if "scanner" not in ports:
        serial_issues.append("扫码枪绑定异常")
    if not all(v in ports for v in VIEWS):
        video_issues.append("机位序列号缺失或重复，禁止按端口猜测视角")
    elif "scanner" not in ports:
        video_issues.append("缺少扫码起点")
    elif shutil.disk_usage(folder).free < CONFIG["minimum_free_bytes"]:
        video_issues.append("试写空间不足")
    else:
        for index in range(len(PACKAGES) * len(LIGHTS)):
            case = Scene(station, index)
            try:
                item = shoot(folder, ports, source, case)
                trials.append(item)
                if item["issues"]:
                    video_issues.append(f"{case.package} · {case.light}，" + "、".join(item["issues"]))
            except (ValueError, OSError, RuntimeError) as exc:
                if str(exc).startswith(("SCAN_", "SCANNER_", "INVALID_BARCODE", "BARCODE_TOO_LONG")):
                    serial_issues.append("扫码中断或出现异码，清空缓冲后重新扫码")
                else:
                    video_issues.append("试录未完成，排查设备后重试")
                break
    times = [t["first_ms"] for t in trials if t["first_ms"] is not None]
    video_ok = not video_issues and len(trials) == 6
    scanner_ok = len(trials) == len(PACKAGES) * len(LIGHTS)
    if not scanner_ok and not serial_issues:
        serial_issues.append("未完成全套扫码检查，需重试")
    serial_ok = not serial_issues and len(weights) == 6 and scanner_ok
    passed = video_ok and serial_ok
    metrics = dict(
        h01_passed=video_ok,
        h02_passed=serial_ok,
        devices=mapping,
        configuration=sha256(json.dumps(CONFIG, sort_keys=True).encode()).hexdigest(),
        protocol=CONFIG["serial"],
        firmware="SIM-1",
        camera="320×180 · H.264 · 10 fps",
        scanner_ok=scanner_ok,
        limits=dict(first_ms=DEADLINE_MS, weight_g=LIMIT_G),
        trials=trials,
        calibration=weights,
        worst_first_ms=max(times, default=None),
    )
    return dict(
        passed=passed,
        simulated=True,
        station=station,
        issues=video_issues + serial_issues,
        metrics=metrics,
        summary="双路试录、扫码和三组参考件检查通过。"
        if passed
        else "本轮自检未通过，请核对异常并重新试验。",
    )


def run(station: str, scenario: str) -> dict:
    if station not in CONFIG["stations"] or scenario not in SCENARIOS:
        raise ValueError("INVALID_TRIAL")
    try:
        with tempfile.TemporaryDirectory(prefix="sim-device-") as out:
            result = check(station, Simulation(station, scenario), Path(out))
    except (OSError, RuntimeError):
        return dict(
            station=station,
            scenario=scenario,
            passed=False,
            simulated=True,
            summary="试录环境不可用，请检查存储和编码器。",
            issues=["试写或回读失败"],
            metrics=dict(h01_passed=False, h02_passed=False),
        )
    return dict(result, scenario=scenario)

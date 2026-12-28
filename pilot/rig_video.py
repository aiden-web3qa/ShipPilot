"""Bounded synthetic 1080p recorder. No hardware discovery, camera input or network I/O."""

import argparse
import hashlib
import json
import os
import platform
import secrets
import shutil
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path

import av
from PIL import Image, ImageDraw

from edge.devices.control import CONFIG
from edge.media.timeline import at, clock

SCENARIOS = ("NORMAL", "FRAME_GAP", "FOREIGN_FRAME", "CLOCK_SKEW")
ROLES = ("俯拍主路", "侧拍", "封签特写", "秤面特写")
WIDTH, HEIGHT, FPS = 1920, 1080, 10
STEP_MS = 1000 // FPS
SHORT = 12
FIRST_LIMIT = 1000
OFFSET_LIMIT = 200
UPLOAD_CHUNK = 300_000  # 10 blocks/s at 24 Mbit/s across all streams
CELL = 32
BITS = 56


def _sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _ms(start):
    return (time.perf_counter_ns() - start) // 1_000_000


def _pace(start, seq):
    delay = (start + seq * STEP_MS * 1_000_000 - time.perf_counter_ns()) / 1e9
    if delay > 0:
        time.sleep(delay)


def _frame(tag, seq, shift):
    # The upper 28 bits identify this trial, station, package and channel. The
    # remaining 10+18 bits carry the sequence number and visible marker in ms.
    stamp = seq * STEP_MS + shift
    code = (tag << 28) | (seq << 18) | stamp
    scene = Image.new("RGB", (WIDTH, HEIGHT), "#183a42")
    draw = ImageDraw.Draw(scene)
    x = 200 + seq * 19 % 540
    draw.rectangle((x, 240, x + 940, 880), fill="#d4a172")
    draw.rectangle((x + 300, 320, x + 620, 790), fill="#f0f3f5")
    draw.rectangle((x + 312, 350, x + 608, 430), fill="#085b55" if tag & 4 else "#b45733")
    draw.text((x + 325, 480), f"SIM  /  {tag:07x}\n{seq:04d}   {stamp} ms", fill="#12303a", font_size=31)
    for j in range(BITS):
        a = 64 + j * CELL
        draw.rectangle((a, 64, a + CELL - 1, 127), fill="white" if (code >> j) & 1 else "black")
    return scene


def _marker(image):
    values = [image.getpixel((64 + j * CELL + CELL // 2, 96))[0] for j in range(BITS)]
    if any(65 < v < 190 for v in values):
        raise ValueError("BAD_MARKER")
    word = sum(1 << j for j, v in enumerate(values) if v > 128)
    return word >> 28, (word >> 18) & 1023, word & 0x3FFFF


def _encode(path, tag, frames, fault, start):
    first = None
    max_lag = 0
    with av.open(
        str(path), "w", format="mpegts", options={"flush_packets": "1", "mpegts_copyts": "1"}
    ) as writer:
        stream = writer.add_stream("libx264", rate=FPS)
        codec = stream.codec_context
        codec.width, codec.height, codec.pix_fmt = WIDTH, HEIGHT, "yuv420p"
        codec.time_base = Fraction(1, 1000)
        codec.thread_count = 1
        codec.options = {
            "preset": "ultrafast",
            "tune": "zerolatency",
            "x264-params": "keyint=10:min-keyint=10:scenecut=0:bframes=0",
        }
        codec.open()
        for i in range(frames):
            _pace(start, i)
            if fault == "FRAME_GAP" and i == 6:
                continue
            identity = tag ^ 4 if fault == "FOREIGN_FRAME" and i == 6 else tag
            frame = av.VideoFrame.from_image(_frame(identity, i, 350 if fault == "CLOCK_SKEW" else 0))
            frame.pts = i * STEP_MS
            frame.time_base = Fraction(1, 1000)
            for packet in stream.encode(frame):
                writer.mux(packet)
                if first is None and path.stat().st_size > 0:
                    first = _ms(start)
                max_lag = max(max_lag, _ms(start) - i * STEP_MS)
        for packet in stream.encode(None):
            writer.mux(packet)
    with path.open("r+b") as f:
        os.fsync(f.fileno())
    _pace(start, frames)
    elapsed = _ms(start)
    return dict(
        first_ms=first,
        record_ms=elapsed,
        max_write_lag_ms=max_lag,
        sha256=_sha(path),
        bytes=path.stat().st_size,
    )


def _copy(path, frames, start):
    # A local paced spool shares disk bandwidth with the encoders. Re-open the
    # target after fsync and compare the whole file, not just its byte count.
    expected = hashlib.sha256()
    blob = bytes(range(250)) * (UPLOAD_CHUNK // 250)
    with path.open("xb") as out:
        for i in range(frames):
            _pace(start, i)
            chunk = i.to_bytes(4, "big") + blob[4:]
            if out.write(chunk) != len(chunk):
                raise OSError("SHORT_WRITE")
            expected.update(chunk)
        out.flush()
        os.fsync(out.fileno())
    _pace(start, frames)
    elapsed = _ms(start)
    count = path.stat().st_size
    return dict(
        upload_bytes=count,
        upload_ms=elapsed,
        upload_kbps=round(count * 8 / max(1, elapsed)),
        upload_verified=count == UPLOAD_CHUNK * frames and _sha(path) == expected.hexdigest(),
    )


def _decode(path, tag, channel, expected, seal):
    issues = []
    gaps = []
    foreign = offset = count = 0
    next_tick = 0
    if _sha(path) != seal["sha256"] or path.stat().st_size != seal["bytes"]:
        issues.append("封存摘要或文件长度不符")
    with av.open(str(path), "r", format="mpegts") as source:
        video = source.streams.video
        if len(video) != 1 or video[0].cctx.name != "h264":
            raise ValueError("INVALID_CODEC")
        video[0].cctx.thread_count = 1
        for f in source.decode(video=0):
            if (f.width, f.height) != (WIDTH, HEIGHT) or f.pts is None or not f.time_base:
                raise ValueError("INVALID_FRAME")
            # copyts preserves the trial's zero origin. Never infer elapsed
            # media time from the decoder's frame count after a dropout.
            c = clock(channel, 0, pts=0, num=f.time_base.numerator, den=f.time_base.denominator)
            pts_ms = at(c, f.pts)
            if count == 0 and not f.key_frame:
                issues.append("起始帧不能独立解码")
            if pts_ms > next_tick:
                gaps.append([next_tick, pts_ms])
            elif pts_ms < next_tick:
                issues.append("帧时间倒退或重叠")
            identity, seq, visible = _marker(f.to_image())
            if identity != tag:
                foreign += 1
            if seq * STEP_MS != pts_ms:
                issues.append("帧序号与显示时间不一致")
            offset = max(offset, abs(visible - pts_ms))
            next_tick = pts_ms + STEP_MS
            count += 1
    if next_tick < expected * STEP_MS:
        gaps.append([next_tick, expected * STEP_MS])
    if count != expected or gaps:
        issues.append("录像缺帧或帧数不符")
    if foreign:
        issues.append("混入相邻包裹或其他机位画面")
    if offset > OFFSET_LIMIT:
        issues.append("可见标记与显示时间偏差超过 200 毫秒")
    if seal["first_ms"] is None or seal["first_ms"] > FIRST_LIMIT:
        issues.append("1 秒内未写入首帧")
    actual_fps = round(count * 100_000 / max(1, seal["record_ms"]))
    if actual_fps < 90 * FPS:
        issues.append("实际录制帧率不足标称值的九成")
    return dict(
        **seal,
        channel=channel,
        role=ROLES[channel - 1],
        frames=count,
        actual_fps_x100=actual_fps,
        file_kbps=round(seal["bytes"] * 8 / max(1, seal["record_ms"])),
        gaps=gaps,
        foreign_frames=foreign,
        max_offset_ms=offset,
        issues=list(dict.fromkeys(issues)),
        passed=not issues,
    )


def _trial(root, station, channels, scenario, frames):
    start = 0

    def go():
        nonlocal start
        start = time.perf_counter_ns()

    barrier = threading.Barrier(channels + 1, action=go, timeout=8)

    def worker(fn, *args):
        barrier.wait()
        return fn(*args, start)

    token = (secrets.randbits(24) << 4) | (int(station == "RC-02") << 3)
    records = [(root / f"view-{i}.ts", token | i) for i in range(channels)]
    with ThreadPoolExecutor(max_workers=channels + 1, thread_name_prefix="rig-stream") as pool:
        copies = pool.submit(worker, _copy, root / "upload.bin", frames)
        recordings = [
            pool.submit(worker, _encode, path, tag, frames, scenario if i == 0 else "NORMAL")
            for i, (path, tag) in enumerate(records)
        ]
        seals = [job.result() for job in recordings]
        upload = copies.result()
        review = [
            pool.submit(_decode, path, tag, i + 1, frames, seals[i])
            for i, (path, tag) in enumerate(records)
        ]
        streams = [job.result() for job in review]
    times = [row["first_ms"] for row in streams if row["first_ms"] is not None]
    return dict(
        streams=streams,
        **upload,
        duration_ms=_ms(start),
        worst_first_ms=max(times) if len(times) == channels else None,
        worst_offset_ms=max(row["max_offset_ms"] for row in streams),
        gap_count=sum(len(row["gaps"]) for row in streams),
        foreign_frames=sum(row["foreign_frames"] for row in streams),
        encoded_bytes=sum(row["bytes"] for row in streams),
    )


def check(station: str, channels: int, scenario: str, *, seconds: int | None = None) -> dict:
    if (
        not isinstance(station, str)
        or station not in CONFIG["stations"]
        or type(channels) is not int
        or channels not in (2, 3, 4)
        or not isinstance(scenario, str)
        or scenario not in SCENARIOS
        or (seconds is not None and (type(seconds) is not int or not 2 <= seconds <= 60))
    ):
        raise ValueError("INVALID_TRIAL")
    frames = SHORT if seconds is None else seconds * FPS
    metrics: dict = dict(
        width=WIDTH,
        height=HEIGHT,
        fps=FPS,
        frames_per_channel=frames,
        encoder="libx264",
        duration_ms=None,
        streams=[],
        worst_offset_ms=None,
        worst_first_ms=None,
        gap_count=None,
        foreign_frames=None,
        encoded_bytes=0,
        upload_bytes=0,
        upload_verified=False,
        upload_target_mbps=24,
        upload_kbps=0,
        codec_build="PyAV " + av.__version__,
        architecture=platform.machine(),
        cpu_threads=os.cpu_count(),
        first_limit_ms=FIRST_LIMIT,
        offset_limit_ms=OFFSET_LIMIT,
    )
    issues = []
    try:
        with tempfile.TemporaryDirectory(prefix="rig-video-") as temp:
            root = Path(temp)
            if shutil.disk_usage(root).free < CONFIG["minimum_free_bytes"] + frames * (
                UPLOAD_CHUNK + channels * 100_000
            ):
                issues.append("试录与模拟补传所需的临时空间不足")
            else:
                metrics.update(_trial(root, station, channels, scenario, frames))
                issues.extend(
                    f"{row['role']} · {item}" for row in metrics["streams"] for item in row["issues"]
                )
                if not metrics["upload_verified"]:
                    issues.append("并发模拟补传回读不符")
                elif metrics["upload_kbps"] < 21600:
                    issues.append("本机并发补传速率低于模拟目标的九成")
    except (OSError, ValueError, RuntimeError, av.error.FFmpegError):
        issues.append("试录、编码、文件回读或并行任务异常，请核对后复测")
    passed = not issues
    message = "模拟试录及并发补传核验通过。" if passed else "模拟机位试录未通过，请查看异常并复测。"
    return dict(
        station=station,
        channels=channels,
        scenario=scenario,
        simulated=True,
        passed=passed,
        issues=issues,
        production_open=False,
        field_signed=False,
        summary=message + "短时合成负载，未验证真实设备、网络或整班能力。",
        metrics=metrics,
    )


def main():
    parser = argparse.ArgumentParser(description="模拟 1080p 多路编码与本机并发补传")
    parser.add_argument("--station", required=True, choices=tuple(CONFIG["stations"]))
    parser.add_argument("--channels", required=True, type=int, choices=(2, 3, 4))
    parser.add_argument("--scenario", choices=SCENARIOS, default="NORMAL")
    parser.add_argument("--seconds", type=int)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.seconds is not None and not 2 <= args.seconds <= 60:
        parser.error("--seconds 取值范围为 2 到 60")
    if args.output and args.output.exists():
        parser.error("请使用未占用的报告路径")
    result = check(args.station, args.channels, args.scenario, seconds=args.seconds)
    text = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf8") as f:
            f.write(text + "\n")
    else:
        print(text)
    if not result["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

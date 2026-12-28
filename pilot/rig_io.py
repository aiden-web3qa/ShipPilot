"""Bounded scanner and scale bench. Simulation or local replay only, never grants a shift."""

import argparse
import json
import re
import time
from collections.abc import Iterable
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

from core.common import Problem, digest, unique_fields, utc
from edge.devices.control import CONFIG
from edge.devices.scanner import Scanner
from edge.scale.parser import Parser, frame
from edge.scale.window import CFG, Window
from pilot.devices import LIMIT_G
from pilot.ports import REFERENCES, STEP_MS, Chunk, Device, Scene

SCENARIOS = (
    "NORMAL",
    "PORT_SWAP",
    "WRONG_DEVICE",
    "SCAN_SPLIT",
    "SCAN_DISCONNECT",
    "SCALE_DRIFT",
    "SCALE_DISCONNECT",
    "OVERLOAD",
    "BAD_CRC",
    "RETRY",
    "ZERO_DRIFT",
    "STUCK_READING",
    "SCAN_STICKY",
)
FORMAT = "rig-io/1"
DEADLINE_MS = 5000
HALF_MS = 150
MAX_BYTES = 4096
MAX_CHUNKS = 128
MAX_FILE = 256 * 1024
ROLES = ("scanner", "scale")
STEPS = [("scan", 0, "")] + [
    (f"{g}-{n}", g, pos) for g in REFERENCES for n, pos in enumerate(("中心", "偏载"))
]
START = datetime(2026, 1, 1, tzinfo=UTC)


class Transport(Protocol):
    """Trusted driver supplies pre-bound devices and timestamped segments on one exclusive handle.

    Each read must honor the remaining hardware timeout. Do not assign different timestamps
    to individual frames delivered in the same chunk. None data is a physical disconnect.
    """

    def enumerate(self, timeout_ms: int) -> tuple[Device, ...]: ...
    def read(self, device: Device, step: str, timeout_ms: int) -> Iterable[Chunk]: ...


def bind(station, devices):
    expected = CONFIG["stations"][station]
    if not isinstance(devices, tuple) or len(devices) != 2:
        return {}
    mapping = {}
    for d in devices:
        if (
            not isinstance(d, Device)
            or d.kind not in ROLES
            or d.serial != expected[d.kind]
            or not isinstance(d.port, str)
            or not re.fullmatch(r"SIM-P[0-9]|COM[1-9][0-9]{0,2}", d.port)
        ):
            return {}
        mapping[d.kind] = d
    if len(mapping) != 2 or devices[0].port == devices[1].port:
        return {}
    return mapping


def events(data, deadline):
    prev = -1
    total = 0
    for idx, event in enumerate(data):
        if time.monotonic_ns() > deadline:
            raise TimeoutError
        if (
            idx >= MAX_CHUNKS
            or not isinstance(event, Chunk)
            or type(event.at_ms) is not int
            or not prev <= event.at_ms <= DEADLINE_MS
            or event.at_ms < 0
        ):
            raise ValueError("INVALID_CHUNK")
        prev = event.at_ms
        if event.data is not None:
            if not isinstance(event.data, bytes) or not 1 <= len(event.data) <= 192:
                raise ValueError("INVALID_CHUNK")
            total += len(event.data)
            if total > MAX_BYTES:
                raise ValueError("TOO_MANY_BYTES")
        yield event
    if time.monotonic_ns() > deadline:
        raise TimeoutError


def stamp(start, ms):
    return utc(start + timedelta(milliseconds=ms))


def consume(station, events, ref, pos, start, epoch):
    gun = Scanner()
    parser = Parser()
    win = Window()
    trace: list[dict] = []
    issues: list[str] = []
    count = scan_count = disconnects = 0
    last_seq = last_t = unit = partial = locked = lock_ms = loaded = None
    start_seq = end_seq = None
    zero_before = zero_after = False
    allow_retry = False
    try:
        for event in events:
            t = event.at_ms
            raw = event.data
            if raw is not None:
                count += len(raw)
            if raw is None:
                gun.disconnect()
                parser.reset()
                win.reset()
                disconnects += 1
                issues.append("电子秤断线，原锁重窗口作废" if ref else "扫码枪断线，丢弃未完成条码")
                allow_retry = True
                break
            if partial is not None and t - partial > HALF_MS:
                issues.append("半帧接收超时，丢弃本次输入")
                allow_retry = True
                break
            if not ref:
                codes = gun.feed(raw)
                scan_count += len(codes)
                if any(code != Scene(station, 0).code for code in codes):
                    issues.append("扫码值与工位测试标签不符")
                if scan_count > 1:
                    issues.append("收到多条条码，请逐件重扫")
                if issues:
                    break
                partial = (t if codes or partial is None else partial) if gun.buffer else None
                continue
            readings = parser.feed(raw)
            partial = (t if readings or partial is None else partial) if parser.buffer else None
            for r in readings:
                current_unit = None
                if not r.error:
                    current_unit = bytes.fromhex(r.raw).split(b"*")[0].rsplit(b",", 1)[1].decode("ascii")
                if r.error:
                    state = r.error
                    issues.append(
                        {
                            "CRC": "报文校验失败",
                            "OVERLOAD": "电子秤过载，停止称量",
                            "HARDWARE_TARE": "硬件去皮未清除",
                        }.get(state, "秤报文格式或量程异常")
                    )
                    allow_retry = state == "CRC"
                elif r.seq is None or (last_seq is not None and r.seq != last_seq + 1):
                    state = "SEQUENCE"
                    issues.append("测量序号缺失、重复或跳变")
                elif last_t is not None and not 0 < t - last_t <= CFG["max_gap_ms"]:
                    state = "TIMING"
                    issues.append("采样间隔异常或批量缓存，需重新回零")
                elif unit is not None and current_unit != unit:
                    state = "UNIT_CHANGED"
                    issues.append("称量中途更换单位，需重新回零")
                elif r.stable is not True:
                    state = "UNSTABLE"
                    issues.append("没有有效的稳定标志")
                elif (not trace and r.mg != 0) or zero_after:
                    state = "ZERO_DRIFT"
                    issues.append("初始未回零或卸载后仍有新增读数")
                else:
                    if r.mg and loaded is None:
                        loaded = t
                    state = win.push(r, t)
                    if state == "ZERO":
                        if trace:
                            issues.append("未锁重即卸载，请重新放置参考件")
                        else:
                            zero_before = True
                    elif state == "LOCK" and win.lock is not None:
                        locked = win.lock // 1000
                        lock_ms = t - loaded
                        start_seq = r.seq - CFG["samples"] + 1
                        end_seq = r.seq
                    elif state == "REVOKE":
                        issues.append("锁重后连续偏离，撤销本次结果")
                    elif locked is not None and r.mg == 0:
                        zero_after = True
                        state = "REMOVED"
                    elif locked is not None and abs(r.mg - locked * 1000) > CFG["revoke_over_g"] * 1000:
                        state = "DEVIATION"
                    elif len(trace) >= 48:
                        issues.append("超出本次采样上限")
                if issues:
                    win.reset()
                trace.append(
                    dict(
                        mono_ms=t,
                        utc=stamp(start, t),
                        seq=r.seq,
                        mg=r.mg,
                        stable=r.stable,
                        unit=current_unit,
                        state=state,
                        window_epoch=win.epoch,
                    )
                )
                last_t = t
                unit = current_unit
                last_seq = r.seq
                if issues:
                    break
            if issues:
                break
    except TimeoutError:
        issues.append("设备读取超时")
        allow_retry = True
    except OSError:
        issues.append("设备读取失败，重新检查接线")
        allow_retry = True
    except ValueError:
        issues.append("输入内容、时间或长度不合法")
    if not issues and (parser.buffer or gun.buffer):
        issues.append("帧尾不完整，请重新读取")
        allow_retry = True
    if not ref and not issues and scan_count != 1:
        issues.append("没有收到完整扫码")
    if ref and not issues:
        if locked is None:
            issues.append("未形成连续稳定的锁重窗口")
        if not zero_after:
            issues.append("参考件移除后未回零")
        if locked is not None and abs(locked - ref) > LIMIT_G:
            issues.append("首次锁重超出参考误差")
    return dict(
        passed=not issues,
        issues=issues,
        role="scale" if ref else "scanner",
        epoch=epoch,
        bytes_received=count,
        disconnects=disconnects,
        scan_count=scan_count,
        retryable=allow_retry,
        reference_g=ref or None,
        position=pos,
        locked_g=locked,
        error_g=None if locked is None else locked - ref,
        lock_ms=lock_ms,
        start_seq=start_seq,
        end_seq=end_seq,
        zero_before=zero_before,
        zero_after=zero_after,
        trace=trace,
    )


def valid_station(station):
    if not isinstance(station, str) or station not in CONFIG["stations"]:
        raise ValueError("INVALID_STATION")


def evaluate(
    station: str,
    source: Transport,
    *,
    scenario="INJECTED",
    start: datetime = START,
    retry: bool | frozenset[str] = False,
):
    """Each retry is a new probe. Never salvage a partial barcode or weighing window."""
    valid_station(station)
    if scenario not in (*SCENARIOS, "REPLAY", "INJECTED") or start.utcoffset() != timedelta(0):
        raise ValueError("PROFILE")
    attempts: list[dict] = []
    rows: list[dict] = []
    faults: list[str] = []
    mapping: dict = {}
    scanned = False
    retries = 0
    for slot, ref, pos in STEPS:
        role = "scale" if ref else "scanner"
        can_retry = retry if isinstance(retry, bool) else slot in retry
        for n in range(1 + int(can_retry)):
            deadline = time.monotonic_ns() + DEADLINE_MS * 1_000_000
            try:
                mapping = bind(station, source.enumerate(DEADLINE_MS))
            except (OSError, ValueError):
                mapping = {}
            if not mapping:
                faults.append("设备序列号、类型或端口与本工位清单不符")
                break
            device = mapping[role]

            def read_segments(device=device, slot=slot, deadline=deadline):
                left = (deadline - time.monotonic_ns()) // 1_000_000
                if left <= 0:
                    raise TimeoutError
                yield from events(source.read(device, slot, left), deadline)

            result = consume(
                station,
                read_segments(),
                ref,
                pos,
                start + timedelta(seconds=6 * len(attempts)),
                len(attempts) + 1,
            )
            result.update(port=device.port, serial=device.serial, slot=slot)
            attempts.append(result)
            if result["retryable"] and n == 0 and can_retry:
                retries += 1
                continue
            if ref:
                rows.append(result)
            else:
                scanned = result["passed"]
            label = f"{ref} g {pos}" if ref else "扫码枪"
            faults.extend(f"{label} · {msg}" for msg in result["issues"])
            break
        if not mapping:
            break
    errors = [abs(r["error_g"]) for r in rows if r["error_g"] is not None]
    delays = [r["lock_ms"] for r in rows if r["lock_ms"] is not None]
    scale_ok = len(rows) == len(STEPS) - 1 and all(r["passed"] for r in rows)
    metrics = dict(
        binding_ok=bool(mapping),
        scanner_ok=scanned,
        scale_ok=scale_ok,
        protocol=CONFIG["serial"]["protocol"],
        baud=CONFIG["serial"]["baud"],
        devices={k: dict(serial=d.serial, port=d.port) for k, d in mapping.items()},
        scan_count=sum(r["scan_count"] for r in attempts),
        retries=retries,
        disconnects=sum(r["disconnects"] for r in attempts),
        bytes_received=sum(r["bytes_received"] for r in attempts),
        calibration=rows,
        error_limit_g=LIMIT_G,
        max_error_g=max(errors, default=None),
        worst_lock_ms=max(delays, default=None),
        unlocked=len(rows) - len(errors),
        mislocks=sum(x > LIMIT_G for x in errors),
        config_sha256=digest(
            [CFG, CONFIG["serial"], CONFIG["scanner"], CONFIG["stations"][station], LIMIT_G, REFERENCES]
        ),
        attempts=[
            {k: v for k, v in item.items() if k != "trace" or not item["passed"]} for item in attempts
        ],
    )
    passed = not faults and scanned and scale_ok
    return dict(
        station=station,
        scenario=scenario,
        simulated=True,
        passed=passed,
        metrics=metrics,
        production_open=False,
        field_signed=False,
        issues=faults,
        summary=(
            "重新连接后完整重测通过，保留首次异常。" if retries else "扫码与三组参考件中心、偏载复测通过。"
        )
        if passed
        else "字节流联调未通过，请核对设备和异常读数。",
    )


def sample(station, scenario):
    valid_station(station)
    if scenario not in SCENARIOS:
        raise ValueError("INVALID_SCENARIO")
    ids = CONFIG["stations"][station]
    port = 1 if scenario == "PORT_SWAP" else 0
    devices = [
        Device(ids["scanner"], "scanner", f"SIM-P{port}"),
        Device(ids["scale"] if scenario != "WRONG_DEVICE" else "SIM-00", "scale", f"SIM-P{1 - port}"),
    ]
    tag = Scene(station, 0).code.encode("ascii") + b"\r\n"
    scan = [(1, tag)]
    if scenario == "SCAN_SPLIT":
        scan = [(i * 3, bytes([v])) for i, v in enumerate(tag)]
    if scenario == "SCAN_STICKY":
        scan = [(1, tag + tag)]
    if scenario in ("SCAN_DISCONNECT", "RETRY"):
        scan = [(1, tag[:5]), (10, None), (15, tag[5:])]
    all_data = {"scan": [scan]}
    if scenario == "RETRY":
        all_data["scan"].append([(1, tag)])
    for step, g, pos in STEPS[1:]:
        fault = scenario if g == 2280 and pos == "偏载" else ""
        err = 5 if fault == "SCALE_DRIFT" else 0
        data = (
            [1 if fault == "ZERO_DRIFT" else 0]
            + [g + err + e for e in (0, 1, -1, 0, 0, 1, 0, -1, 0, 0)]
            + [0]
        )
        chunks: list[tuple[int, bytes | None]] = []
        for seq, val in enumerate(data):
            t = seq * STEP_MS
            number = 1 if fault == "STUCK_READING" and seq else seq
            mode = "OL" if fault == "OVERLOAD" and seq == 5 else "S"
            msg = (
                frame(number, str(val), mode=mode)
                if pos == "偏载"
                else frame(number, f"{val // 1000}.{val % 1000:03}", "kg", mode)
            )
            if fault == "BAD_CRC" and seq == 5:
                msg = msg[:-3] + b"X\r\n"
            chunks.append((t, msg[:5]))
            if fault == "SCALE_DISCONNECT" and seq == 5:
                chunks.append((t + 1, None))
            chunks.append((t + 2, msg[5:]))
        all_data[step] = [chunks]
    return dict(
        format=FORMAT,
        station=station,
        start_utc=utc(START),
        devices=[asdict(d) for d in devices],
        probes={
            s: [[[t, None if raw is None else raw.hex()] for t, raw in probe] for probe in attempts]
            for s, attempts in all_data.items()
        },
    )


def shape(ok):
    if not ok:
        raise ValueError("INVALID_REPLAY")


def unpack(chunks):
    shape(isinstance(chunks, list) and 1 <= len(chunks) <= MAX_CHUNKS)
    parsed = []
    for pair in chunks:
        shape(isinstance(pair, list) and len(pair) == 2)
        t, h = pair
        shape(h is None or (isinstance(h, str) and re.fullmatch(r"(?:[0-9a-fA-F]{2}){1,192}", h)))
        parsed.append(Chunk(t, None if h is None else bytes.fromhex(h)))
    return tuple(events(parsed, time.monotonic_ns() + DEADLINE_MS * 1_000_000))


class Replay:
    def __init__(self, station, data):
        valid_station(station)
        shape(
            isinstance(data, dict) and set(data) == {"format", "station", "start_utc", "devices", "probes"}
        )
        shape(data["station"] == station and data["format"] == FORMAT)
        start = data["start_utc"]
        shape(
            isinstance(start, str)
            and re.fullmatch(r"20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z", start)
        )
        self.start = datetime.fromisoformat(start)
        shape(isinstance(data["devices"], list) and len(data["devices"]) == 2)
        for d in data["devices"]:
            shape(
                isinstance(d, dict)
                and set(d) == {"serial", "kind", "port"}
                and all(isinstance(v, str) and 1 <= len(v) <= 32 for v in d.values())
            )
        self.devices = tuple(Device(**d) for d in data["devices"])
        probes = data["probes"]
        shape(isinstance(probes, dict) and set(probes) == {s for s, _, _ in STEPS})
        self.pending = {}
        for slot, groups in probes.items():
            shape(isinstance(groups, list) and 1 <= len(groups) <= 2)
            self.pending[slot] = [unpack(chunks) for chunks in groups]

    def enumerate(self, timeout_ms):
        return self.devices

    def read(self, device, step, timeout_ms):
        shape(device in self.devices and self.pending[step])
        return self.pending[step].pop(0)


def replay(station, data, scenario="REPLAY"):
    source = Replay(station, data)
    report = evaluate(
        station,
        source,
        scenario=scenario,
        start=source.start,
        retry=frozenset(step for step, p in source.pending.items() if len(p) > 1),
    )
    if report["metrics"]["binding_ok"]:
        shape(not any(source.pending.values()))
    return report


def check(station: str, scenario: str) -> dict:
    return replay(station, sample(station, scenario), scenario)


def local_path(path: Path):
    shape(
        path.suffix.lower() == ".json"
        and not str(path).startswith(("\\\\", "//"))
        and ":" not in str(path)[len(path.drive) :]
    )
    shape(not any(p.is_symlink() or p.is_junction() for p in [*reversed(path.parents), path]))
    shape(not path.is_reserved())


def read_file(path: Path):
    local_path(path)
    shape(path.is_file() and path.stat().st_size <= MAX_FILE)
    with path.open("rb") as stream:
        raw = stream.read(MAX_FILE + 1)
    shape(len(raw) <= MAX_FILE)
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_fields)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--station", required=True, choices=tuple(CONFIG["stations"]))
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--scenario", choices=SCENARIOS)
    group.add_argument("--replay", type=Path)
    parser.add_argument("--write-sample", type=Path)
    args = parser.parse_args()
    try:
        if args.replay:
            shape(not args.write_sample)
            report = replay(args.station, read_file(args.replay))
        else:
            scenario = args.scenario or "NORMAL"
            payload = sample(args.station, scenario)
            if args.write_sample:
                local_path(args.write_sample)
                with args.write_sample.open("x", encoding="utf8") as out:
                    json.dump(payload, out, ensure_ascii=False, indent=2)
            report = replay(args.station, payload, scenario)
    except (OSError, ValueError, TypeError, RecursionError, OverflowError, Problem) as e:
        raise SystemExit("无法读取或生成本地测试轨迹，请检查文件格式、工位和输出文件名。") from e
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

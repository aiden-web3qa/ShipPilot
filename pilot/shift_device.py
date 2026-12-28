"""Local recovery trial for adjacent parcels. No production or pilot permit is changed."""

import json
import tempfile
from copy import deepcopy
from hashlib import sha256
from math import ceil
from pathlib import Path

import rfc8785

from core.common import digest
from edge.devices.control import CONFIG
from edge.media.timeline import at
from edge.seal import fingerprint, finish
from pilot import devices
from pilot.ports import FRAMES, STEP_MS, VIEWS, Scene, Simulation

SCENARIOS = (
    "NORMAL",
    "MAIN_STOP",
    "FOREIGN_FRAME",
    "MISBIND",
    "STALE_BINDING",
    "SCALE_DRIFT",
    "SCAN_SPLIT",
    "FILE_CHANGED",
)
# These versions belong to the isolated pair, not to the site's current order mapping.
CURRENT_VERSION = 2
CLOCK_LIMIT_MS = 200
LABELS = ("前单", "后单")


class TrialSource(Simulation):
    def picture(self, device, case, n):
        if self.fault == "MAIN_STOP" and device.serial == self.bindings["top"] and n >= FRAMES // 2:
            return None
        return super().picture(device, case, n)


def _identity(case):
    return digest([case.station, case.code])


def _capture(root, case, scenario):
    """Write both streams and an independent canonical trial manifest before inspecting assignments."""
    source = TrialSource(case.station, scenario)
    ports = devices.bind(case.station, source.enumerate())
    if not ports:
        raise ValueError("DEVICE_BINDING")
    trial = devices.shoot(root, ports, source, case)
    grams = (1910, 2280)[case.index]
    weight = devices.weigh(source.weigh(ports["scale"], grams, True), grams, True)
    lock = next((r["t"] for r in weight["trace"] if r["state"] == "LOCK"), None)
    issues = trial["issues"] + weight["issues"]
    streams = {}
    for view, observed in trial["streams"].items():
        path = root / f"{case.index}-{view}.ts"
        size, sha = fingerprint(path)
        if sha != observed["sha256"]:
            issues.append("写盘期间摘要变化")
        streams[view] = dict(sha256=sha, bytes=size, frames=observed["frames"])
    top_frames = streams.get("top", {}).get("frames", 0)
    if top_frames is not None and top_frames < FRAMES:
        issues.append("主路停写，核对缺失区间后重新试录")
    record = dict(
        station=case.station,
        identity=_identity(case),
        binding_version=CURRENT_VERSION - int(scenario == "STALE_BINDING"),
        scan_ok=True,
        first_ms=ceil(trial["first_ms"]) if trial["first_ms"] is not None else None,
        reference_g=grams,
        locked_g=round(weight["locked_g"]) if weight["locked_g"] is not None else None,
        lock_at_ms=lock,
        samples=weight["samples"],
        trace_sha256=digest(weight["trace"]),
        streams=streams,
        issues=issues,
    )
    partial = root / f"{case.index}.json.part"
    partial.write_bytes(rfc8785.dumps(record))
    path = finish(partial)
    return path, digest(record)


def _inspect(root, case, snapshot):
    """Match by parcel and version, then re-hash and decode against the expected visual marker."""
    manifest, pin = snapshot
    try:
        raw = manifest.read_bytes()
    except OSError:
        return _blocked(case, "无法回读本单试录清单")
    if sha256(raw).hexdigest() != pin:
        return _blocked(case, "试录清单摘要变化，隔离后重新核对")
    seal = json.loads(raw)
    record = deepcopy(seal)
    issues = record["issues"]
    matched = record.pop("identity") == _identity(case) and record["station"] == case.station
    current = record["binding_version"] == CURRENT_VERSION
    if not matched:
        issues.append("材料错绑，隔离本单并核对实际归属")
    if not current:
        issues.append("绑定版本已过期，重新核对后再试录")
    aligned = []
    verified = 0
    boundary_ok = True
    for view in VIEWS:
        stream = record["streams"].get(view)
        if not stream:
            issues.append("缺少试录片段")
            boundary_ok = False
            continue
        path = root / f"{manifest.stem}-{view}.ts"
        stream["verified"] = False
        if fingerprint(path) != (stream["bytes"], stream["sha256"]):
            issues.append("封存后文件长度或摘要改变")
            boundary_ok = False
            continue
        result = devices.replay(path, case, view)
        if result["issues"] or result["sha256"] != stream["sha256"]:
            issues.extend(result["issues"] or ["回读时文件摘要改变"])
            boundary_ok = False
            continue
        stream["verified"] = matched and current
        verified += int(stream["verified"])
        # Replay checked every decoded PTS increment against STEP_MS and rejected all gaps.
        origin = result["clock"]
        start = at(origin, result["first_pts"])
        end = at(origin, result["last_pts"])
        tick = record["lock_at_ms"]
        if tick is not None and start <= tick <= end:
            aligned.append(min(abs(tick - t) for t in range(start, end + 1, STEP_MS)))
    error = max(aligned) if len(aligned) == len(VIEWS) else None
    if error is None or error > CLOCK_LIMIT_MS:
        issues.append("无法在两路完整录像中定位锁重时刻")
    record.update(
        label=LABELS[case.index],
        passed=not issues and verified == len(VIEWS),
        binding_ok=matched and current,
        boundary_ok=boundary_ok,
        manifest_sha256=pin,
        seal=seal,
        lock_error_ms=error,
        verified_files=verified,
        issues=list(dict.fromkeys(issues)),
    )
    return record


def _blocked(case, reason):
    return dict(
        label=LABELS[case.index],
        passed=False,
        issues=[reason],
        streams={},
        binding_ok=False,
        boundary_ok=False,
        verified_files=0,
        scan_ok=False,
        first_ms=None,
        reference_g=None,
        locked_g=None,
        binding_version=None,
        manifest_sha256=None,
    )


def _trial(root, pair, scenario):
    captured = []
    for case in pair:
        try:
            captured.append(_capture(root, case, scenario if case.index else "NORMAL"))
        except ValueError as exc:
            if str(exc) != "SCAN_DISCONNECT":
                raise
            captured.append(None)
    if scenario == "MISBIND":
        # Swap the entire records, keeping every on-disk hash, object count and byte length valid.
        captured.reverse()
    if scenario == "FILE_CHANGED":
        path = root / "1-side.ts"
        buf = path.read_bytes()
        path.write_bytes(buf[:-1] + bytes([buf[-1] ^ 1]))
    return [
        _inspect(root, case, snap) if snap else _blocked(case, "扫码断线，清空缓冲后重新扫码")
        for case, snap in zip(pair, captured, strict=True)
    ]


def check(station: str, scenario: str) -> dict:
    if (
        not isinstance(station, str)
        or station not in CONFIG["stations"]
        or not isinstance(scenario, str)
        or scenario not in SCENARIOS
    ):
        raise ValueError("INVALID_TRIAL")
    pair = [Scene(station, i) for i in range(len(LABELS))]
    try:
        with tempfile.TemporaryDirectory(prefix="shift-boundary-") as folder:
            orders = _trial(Path(folder), pair, scenario)
    except (OSError, RuntimeError, ValueError):
        orders = [_blocked(case, "无法完成设备核对、试录或清单回读，请检查设备和存储") for case in pair]
    verified = sum(r["verified_files"] for r in orders)
    expected = len(pair) * len(VIEWS)
    issues = [f"{r['label']} · {msg}" for r in orders for msg in r["issues"]]
    metrics = dict(
        orders=orders,
        quarantined=[r["label"] for r in orders if not r["passed"]],
        boundary_ok=all(r["boundary_ok"] for r in orders),
        binding_ok=all(r["binding_ok"] for r in orders),
        binding_version=CURRENT_VERSION,
        files_ok=verified == expected,
        verified_files=verified,
        expected_files=expected,
        worst_first_ms=max((r["first_ms"] for r in orders if r["first_ms"] is not None), default=None),
        clock_limit_ms=CLOCK_LIMIT_MS,
    )
    passed = not issues and verified == expected and not metrics["quarantined"]
    return dict(
        station=station,
        scenario=scenario,
        passed=passed,
        simulated=True,
        issues=issues,
        metrics=metrics,
        summary="前后两单试录、锁重、归属和封存核对通过，等待主管复核。"
        if passed
        else "保持停单，隔离异常材料，核对绑定与设备后重新试录。",
    )

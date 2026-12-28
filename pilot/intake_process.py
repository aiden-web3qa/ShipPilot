"""Separate immutable RC-02 unboxing supplement. The caller owns the workstation lock.

The original signed trial is read-only. The caller pins the canonical result's
digest to the original attempt and operator when it is uploaded or reviewed.
"""

import json
import os
import time
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path

import rfc8785

from core.common import digest, now, utc
from pilot import field_camera, field_record, rc_business, rc_capture, rc_log
from pilot import field_serial as wire
from pilot import intake_media as media
from pilot import intake_scale as scale
from pilot.field_record import require
from pilot.live_log import location

CONDITIONS = {"INTACT": "完好", "DAMAGED": "破损", "SHORT": "短少", "WRONG": "错货", "UNCERTAIN": "待核实"}
FAULTS = ("NORMAL", *scale.FAULTS, *media.FAULTS)
FORMAT = "rc-intake/1"


def _judgement(condition, note):
    require(type(condition) is str and condition in CONDITIONS, "INTAKE_CONDITION")
    require(
        type(note) is str
        and len(note) <= 200
        and note.isprintable()
        and (condition == "INTACT" or note.strip()),
        "INTAKE_NOTE",
    )
    return condition, note.strip()


def _scope(report):
    lane = report["lane"]
    e = lane["evidence"]
    sim = report["serial_simulated"]
    require(
        report["station"] == "RC-02"
        and report["passed"] is True
        and lane["passed"] is True
        and report["camera_simulated"] is sim
        and type(sim) is bool
        and report["production_open"] is False
        and report["serial"]["locked_g"] == e["locked_g"]
        and report["serial"]["tracking"] == rc_capture.TRACKING,
        "INTAKE_SOURCE",
    )
    return dict(
        format=FORMAT,
        station="RC-02",
        attempt=report["attempt"],
        tracking=rc_capture.TRACKING,
        profile_sha256=report["profile_sha256"],
        source_sha256=e["source_sha256"],
        return_id=e["return_id"],
        evidence_id=e["evidence_id"],
        intake_id=e["intake_id"],
        receipt_id=e["receipt_id"],
        simulated=sim,
        opening_simulated=sim,
        components_simulated=sim,
        inspection_simulated=sim,
        protocol=report["serial"]["protocol"],
        production_open=False,
        field_signed=False,
        platform_connected=False,
    )


def _source(base, report, out):
    base = location(Path(base))
    require(not out.resolve().is_relative_to(base.resolve()), "INTAKE_OVERLAP")
    attempt = base / "attempt.json"
    if attempt.exists():
        pin = field_camera._sha(rc_log.safe(attempt))
        require(
            attempt.stat().st_nlink == 1
            and digest(rc_log.unpack(attempt, pin, rc_log.RECORD)) == digest(report),
            "INTAKE_SOURCE",
        )
    require(rc_business.verify(base, report, report["lane"]), "INTAKE_SOURCE")
    return _scope(report)


def _usb(pipe, config):
    """Only trusted step prompts and scrubbed samples cross the bounded watchdog pipe."""

    def send(kind, value):
        pipe.send_bytes(json.dumps([kind, value], ensure_ascii=True, allow_nan=False).encode("ascii"))

    def ask(value):
        send("STEP", value)
        require(pipe.recv_bytes(1) == b"1", "OPERATOR_CANCELLED")
        return True

    def confirm(text):
        pair.check()
        ask(scale.RESCAN if "扫码缓存" in text else text)
        pair.check()
        return True

    with pipe:
        try:
            ask(None)
            with ExitStack() as stack:
                serial = config["serial"]
                driver = wire._USB(serial, confirm, stack)
                origin = time.monotonic_ns()
                pair = media.Pair(config["out"], config["cameras"], origin)
                stack.callback(pair.close)
                pair.wait()

                def clock():
                    return (time.monotonic_ns() - origin) // wire.MS

                rows, events = scale.collect(
                    driver, serial["protocol"], origin, confirm, clock, config["ice"], config["other"]
                )
                pair.check()
                ask({"inspect": [row["g"] for row in rows]})
                events["inspection"] = clock()
                driver.check()
                pair.check()
                time.sleep(0.38)
            send("RESULT", [rows, events, [job.result() for job in pair.jobs]])
        except ValueError as exc:
            code = str(exc)
            send(
                "ERROR",
                code
                if code.isascii()
                and code.replace("_", "").isupper()
                and code.replace("_", "").isalnum()
                and len(code) < 60
                else "INTAKE_DEVICE",
            )
        except Exception:
            send("ERROR", "INTAKE_DEVICE")


def _capture(out, scope, gross, confirm, serial, cameras, ice, other, fault):
    if serial is not None:
        config = dict(out=str(out), serial=serial, cameras=cameras, ice=ice, other=other)
        return wire._watchdog(config, confirm, None, target=_usb, timeout=20)
    origin = time.monotonic_ns()

    def accept(text):
        require(confirm(text), "OPERATOR_CANCELLED")
        driver.tick += 200 * wire.MS

    def clock():
        return (driver.tick - origin) // wire.MS

    driver = scale.Virtual(fault, accept, origin, gross, ice, other)
    rows, events = scale.collect(driver, scope["protocol"], origin, accept, clock, ice, other)
    accept({"inspect": [row["g"] for row in rows]})
    events["inspection"] = clock()
    return rows, events, media.simulate(out, scope["attempt"], events["inspection"], fault)


def run(
    base: Path,
    report: dict,
    *,
    out: Path,
    serial=None,
    cameras=None,
    condition="INTACT",
    note="",
    prompt=None,
    cancelled=None,
    fault="NORMAL",
    inspect=None,
    ice_present=True,
    other_present=False,
):
    """Acquire once into a new directory. Failures retain partial files and never publish result.json."""
    report, serial, cameras = deepcopy((report, serial, cameras))
    out = location(Path(out))
    require(not out.exists(), "INTAKE_EXISTS")
    require(type(ice_present) is type(other_present) is bool, "INTAKE_ITEMS")
    require(fault in FAULTS and (serial is None or fault == "NORMAL"), "INTAKE_FAULT")
    require(
        rc_capture.profile(serial, cameras) == report["profile_sha256"]
        and report["serial_simulated"] is (serial is None),
        "PROFILE_MISMATCH",
    )
    require(serial is None or (os.name == "nt" and callable(prompt)), "OPERATOR_REQUIRED")
    if inspect is None:
        condition, note = _judgement(condition, note)
    scope = _source(base, report, out)
    gross = report["serial"]["locked_g"]
    selected = []

    def active():
        return cancelled is None or not cancelled()

    def confirm(value):
        if not active():
            return False
        if value is None:
            return True
        if isinstance(value, dict):
            choice, observation = _judgement(*(inspect() if inspect else (condition, note)))
            selected.append((choice, observation))
            pack, ice, other, product = value["inspect"]
            value = (
                f"请对镜头展示商品全貌和异常细节。包材 {pack} 克，冰袋 {ice} 克，"
                f"其他辅材 {other} 克，商品 {product} 克。"
                f"确认本次验货记录为「{CONDITIONS[choice]}」，备注「{observation or '无'}」。"
            )
        return (prompt is None or prompt(value) is True) and active()

    out.mkdir(parents=True, exist_ok=False)
    started = utc(now())
    require(
        confirm(
            "请核对 RC-02 的 IN-9016 退件及交接编号，确认已停单、两路取景无买家信息。"
            "请保持封箱，准备连续录像，拆封后不可重录替代。"
            + ("本次为模拟演练。" if serial is None else "实物作业限 150 秒。")
        ),
        "OPERATOR_CANCELLED",
    )
    rows, events, streams = _capture(
        out, scope, gross, confirm, serial, cameras, ice_present, other_present, fault
    )
    require(active(), "OPERATOR_CANCELLED")
    (decision,) = selected
    weights = scale.evaluate(rows, scope["protocol"], events, gross)
    files = media.check(
        out, streams, events, scope["simulated"], scope["attempt"], other_present, write=True
    )
    result = (
        scope
        | weights
        | dict(
            started=started,
            ended=utc(now()),
            condition=decision[0],
            note=decision[1],
            measurements=rows,
            events=events,
            streams=streams,
            files=files,
        )
    )
    require(active(), "OPERATOR_CANCELLED")
    require(set(files) == {p.name for p in out.iterdir()}, "INTAKE_FILES")
    field_record.store(out / "result.json", result)
    return result


def verify_artifacts(report, result, *, out):
    """Verify the supplement where the reference report was already authenticated upstream."""
    try:
        from datetime import datetime

        out = location(Path(out))
        expected = _scope(report)
        path = out / "result.json"
        require(
            field_record.read_file(path, 2 * 1024**2) == rfc8785.dumps(result)
            and path.stat().st_nlink == 1,
            "INTAKE_RESULT",
        )
        events, rows, streams = result["events"], result["measurements"], result["streams"]
        require(set(events) == {"scan", "outside", "opened", *scale.LABELS, "inspection"}, "INTAKE_ORDER")
        condition, note = _judgement(result["condition"], result["note"])
        started, ended = result["started"], result["ended"]
        require(
            started.endswith("Z")
            and ended.endswith("Z")
            and datetime.fromisoformat(started) <= datetime.fromisoformat(ended),
            "INTAKE_TIME",
        )
        weights = scale.evaluate(rows, expected["protocol"], events, report["serial"]["locked_g"])
        files = media.check(
            out, streams, events, expected["simulated"], expected["attempt"], weights["other_g"] > 0
        )
        require({p.name for p in out.iterdir()} == {"result.json", *files}, "INTAKE_FILES")
        expected.update(
            weights,
            started=started,
            ended=ended,
            condition=condition,
            note=note,
            measurements=rows,
            events=events,
            streams=streams,
            files=files,
        )
        require(digest(result) == digest(expected), "INTAKE_MISMATCH")
    except (KeyError, TypeError, OSError, IndexError, AttributeError, OverflowError, RuntimeError) as exc:
        raise ValueError("INTAKE_INVALID") from exc
    return True


def verify(base, report, result, *, out):
    _source(base, report, location(Path(out)))
    return verify_artifacts(report, result, out=out)

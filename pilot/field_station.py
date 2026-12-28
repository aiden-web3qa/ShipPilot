"""Local, explicit ST-03 USB tests followed by one disposable H08 business rehearsal."""

import argparse
import hashlib
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

from core.common import Problem, decode, digest, now, utc
from pilot import field_camera as video
from pilot import field_record as record
from pilot import field_serial as wire
from pilot.field_lane import run_lane
from pilot.persist_service import locked
from pilot.ports import LIGHTS, PACKAGES


def _profile(serial, cameras, fault, visual):
    if fault not in wire.SCENARIOS or visual not in video.SCENARIOS:
        raise ValueError("SCENARIO")
    if serial is not None:
        wire.validate_config(serial)
    if cameras is not None:
        cameras = video.validate_config(cameras)
    if serial is not None or cameras is not None:
        record.require(fault == visual == "NORMAL", "SIMULATION_ONLY")
    return digest(dict(station="ST-03", serial=serial, cameras=cameras, fault=fault, visual=visual))


def sample(report, folder, serial, cameras, prompt, *, original=False):
    job = None
    prepared = (
        video.prepare_pair()
        if original and serial is None and cameras is None and report["visual"] == "NORMAL"
        else None
    )
    with (
        video.preload() if cameras is not None else nullcontext() as worker,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):

        def trigger(scan_ns):
            nonlocal job
            if job is not None:
                return False
            report["scanned"] = True
            scanned_at = utc(now())
            if original:
                report["scan_at"] = scanned_at
            opts: dict = {"worker": worker} if cameras is not None else {}
            if prepared is not None:
                opts["prepared"] = prepared
            if original and cameras is None and serial is not None:
                opts["simulated_seconds"] = 20
            job = pool.submit(
                video.capture, folder / "clips", cameras, report["visual"], scan_ns=scan_ns, **opts
            )
            record.store(folder / "scan.json", {"attempt": report["attempt"], "at": scanned_at})
            return True

        report["serial"] = wire.run_serial(serial, report["fault"], on_step=prompt, on_scan=trigger)
        if job is not None:
            report["camera"] = job.result()
    issues = report["issues"]
    issues.extend(record.gate(report))
    for key in ("serial", "camera"):
        if report[key]:
            issues.extend(report[key]["issues"])
    if report["camera"]:
        issues.extend(report["camera"]["timing_issues"])
    if issues:
        return
    camera = report["camera"]
    # Bind bytes from the two capture streams before starting the disposable business environment.
    clips = record.file_index(folder)
    if clips != {s["file"]: s["sha256"] for s in camera["streams"]}:
        issues.append("CLIP_MISMATCH")
        return


def _collect(report, folder, serial, cameras, prompt):
    sample(report, folder, serial, cameras, prompt)
    issues = report["issues"]
    if issues:
        return
    report["lane"] = lane = run_lane(report["serial"]["tracking"], report["serial"]["locked_g"])
    if not record.lane_ok(lane, report["serial"]["locked_g"]):
        issues.extend(["LANE_CHECK", *lane["issues"]])


def run(
    folder: Path,
    *,
    serial=None,
    cameras=None,
    fault="NORMAL",
    visual="NORMAL",
    package=PACKAGES[0],
    light=LIGHTS[0],
    prompt=None,
):
    profile = _profile(serial, cameras, fault, visual)
    record.require(package in PACKAGES and light in LIGHTS, "SCENE")
    real = serial is not None or cameras is not None
    if real:
        record.require(os.name == "nt" and callable(prompt), "OPERATOR_REQUIRED")
    record.require(
        not any(p.is_symlink() or p.is_junction() for p in folder.absolute().parents), "UNSAFE_PATH"
    )
    folder.mkdir(parents=True, exist_ok=False)
    report = dict(
        format=record.FORMAT,
        station="ST-03",
        attempt=uuid4().hex,
        started=utc(now()),
        profile_sha256=profile,
        package=package,
        light=light,
        fault=fault,
        visual=visual,
        serial_simulated=serial is None,
        camera_simulated=cameras is None,
        simulated=True,
        field_signed=False,
        production_open=False,
        scanned=False,
        passed=False,
        serial=None,
        camera=None,
        lane=None,
        issues=[],
    )
    record.store(folder / "started.json", report)
    try:
        guard = locked(Path(os.environ["LOCALAPPDATA"]) / "ShipPilotField") if real else nullcontext()
        with guard:
            if real and not prompt(
                f"请确认工位 ST-03 已停单，准备{package}和{light}光照，镜头内只有测试件。"
                "扫码后即开始录像。仅在确认现场允许采集后按回车。"
            ):
                report["issues"].append("OPERATOR_CANCELLED")
            else:
                _collect(report, folder, serial, cameras, prompt)
    except (KeyboardInterrupt, EOFError):
        report["issues"].append("OPERATOR_CANCELLED")
    except Exception:
        # Never write OS messages, USB identifiers or operator input into the report.
        report["issues"].append("STATION_IO")
    report["issues"] = list(dict.fromkeys(report["issues"]))
    report["ended"] = utc(now())
    if report["ended"] < report["started"]:
        report["issues"].append("CLOCK_REVERSED")
    report["passed"] = not report["issues"]
    return report, record.seal(folder, report)


def summarize(parent):
    """Include interrupted attempts. Local grouping does not authenticate the operator or the file."""
    data = []
    interrupted = 0
    scanned_unfinished = 0
    for folder in sorted(parent.iterdir()):
        if not folder.is_dir() or folder.is_symlink() or folder.is_junction():
            continue
        if not (folder / "started.json").exists() and not (folder / "report.json").exists():
            continue
        if not (folder / "report.json").exists():
            interrupted += 1
            scanned_unfinished += int((folder / "scan.json").exists())
            continue
        raw = record.read_file(folder / "report.json", record.MAX_REPORT)
        data.append(record.verify(folder, hashlib.sha256(raw).hexdigest()))
    record.require(data or interrupted, "NO_RECORDS")
    return dict(
        field_signed=False,
        production_open=False,
        authenticated=False,
        completed=len(data),
        interrupted=interrupted,
        interrupted_after_scan=scanned_unfinished,
        groups=record.statistics(data),
    )


def _prompt(message):
    return not input(message + "　输入任意文字后回车可取消。").strip()


def _load(path):
    if path is None:
        return None
    config = decode(record.read_file(path, 8192))
    record.require(type(config) is dict, "INVALID_PROFILE")
    return config


def _main(args):
    if args.verify or args.summary or args.list_serial or args.list_cameras:
        record.require(
            not any(
                (args.serial, args.cameras, args.output, args.fault, args.visual, args.package, args.light)
            ),
            "OPTION_CONFLICT",
        )
        if args.verify:
            result = record.verify(args.verify, (args.sha256 or "").lower())
            print("文件校验通过", result["attempt"], "试运行通过" if result["passed"] else "试运行未通过")
            return 0 if result["passed"] else 1
        record.require(args.sha256 is None, "OPTION_CONFLICT")
        if args.summary:
            print("本机汇总只检查记录内部一致性，未核对单独保存的摘要。")
            result = summarize(args.summary)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return int(bool(result["interrupted"] or any(g["failed"] for g in result["groups"])))
        print(json.dumps(video.list_devices() if args.list_cameras else wire.list_devices(), indent=2))
        return 0
    record.require(args.sha256 is None, "OPTION_CONFLICT")
    folder = args.output or Path("artifacts/field-runs") / uuid4().hex
    serial, cameras = _load(args.serial), _load(args.cameras)
    print(
        "ST-03 单工位试运行　扫码与称重",
        "模拟" if serial is None else "真机",
        "　双路相机",
        "模拟" if cameras is None else "真机",
        flush=True,
    )
    print("使用测试单 OUT-0081。业务封存使用合成录像，现场片段只保存在本次目录。", flush=True)
    print("记录目录", folder.absolute(), flush=True)
    for k in tuple(os.environ):
        if k.startswith(("CELERY_", "P2_REDIS_", "SHIP_BACKUP_DIR", "SHIP_WITNESS_DIR")):
            os.environ.pop(k)
    report, pin = run(
        folder,
        serial=serial,
        cameras=cameras,
        fault=args.fault or "NORMAL",
        visual=args.visual or "NORMAL",
        package=args.package or PACKAGES[0],
        light=args.light or LIGHTS[0],
        prompt=_prompt,
    )
    record.verify(folder, pin)
    print("请单独保存 report.json 的 SHA-256", pin)
    print("试运行通过" if report["passed"] else "试运行未通过", " · ".join(report["issues"]))
    if report["camera"]:
        for row in report["camera"]["streams"]:
            print(row["role"], "首帧写入", row["first_ms"], "毫秒　解码", row["frames"], "帧")
    if report["lane"] and report["lane"]["passed"]:
        e = report["lane"]["evidence"]
        print("模拟封存净重", e["net_g"], "克　签收", e["receipts"], "份　剩余名额", e["remaining"])
    print("不签认现场条件，不开放生产入口。")
    return 0 if report["passed"] else 1


def main():
    ap = argparse.ArgumentParser(description="单工位试运行。默认全模拟，真机仅按本机指定的配置接入。")
    modes = ap.add_mutually_exclusive_group()
    modes.add_argument("--verify", type=Path)
    modes.add_argument("--summary", type=Path)
    modes.add_argument("--list-serial", action="store_true")
    modes.add_argument("--list-cameras", action="store_true")
    ap.add_argument("--sha256")
    ap.add_argument("--serial", type=Path)
    ap.add_argument("--cameras", type=Path)
    ap.add_argument("--output", type=Path)
    ap.add_argument("--fault", choices=wire.SCENARIOS)
    ap.add_argument("--visual", choices=video.SCENARIOS)
    ap.add_argument("--package", choices=PACKAGES)
    ap.add_argument("--light", choices=LIGHTS)
    try:
        return _main(ap.parse_args())
    except FileExistsError:
        print("记录目录已存在，请为每次试运行指定新目录。", file=sys.stderr)
    except (OSError, Problem, ValueError, TypeError, RuntimeError) as exc:
        reason = str(exc)
        if len(reason) > 60 or not reason.replace("_", "").isalnum() or not reason.isascii():
            reason = "INVALID_INPUT_OR_IO"
        print("配置、目录或证据校验失败", reason, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

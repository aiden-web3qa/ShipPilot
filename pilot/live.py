"""Start a foreground ST-03 monitor or run a bounded original-media exercise on a new directory."""

import argparse
import os
import sqlite3
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

from core.common import Problem
from pilot.field_record import require
from pilot.field_station import _load, _prompt
from pilot.live_devices import SCENARIOS
from pilot.live_log import ID, verify_run
from pilot.live_service import Service, next_parcel
from pilot.ports import LIGHTS, PACKAGES

LABELS = {
    "STARTING": "正在识别设备",
    "READY": "设备就绪",
    "VERIFYING": "正在复核身份",
    "PAUSED": "正在采集",
    "OFFLINE": "设备离线",
    "STOPPED": "已停止",
}
OUTCOMES = {"VERIFIED": "原片与签收已核验", "BLOCKED": "拦截", "INTERRUPTED": "中断待核对"}


def describe(service):
    view = service.status()
    print(
        LABELS[view["state"]],
        "· 启动序号",
        view["boot"],
        "· 设备代次",
        view["epoch"],
        "· 监测轮次",
        view["polls"],
        "· 重连成功",
        view["recoveries"],
        "· 距下次检查",
        view["retry_ms"],
        "毫秒",
        " ".join(view["issues"]),
        flush=True,
    )
    if view["hold"]:
        print(
            "上次作业中断。请先检查该编号目录中的原片和业务凭证。确认后输入 ack", view["hold"], flush=True
        )


def display(row):
    print(OUTCOMES[row["state"]], row["attempt"], row["reason"], flush=True)
    if row["receipt"]:
        print("净重", row["net_g"], "克 · 签收编号", row["receipt"], flush=True)


def log_pin(service):
    require(bool(service.pin), "NO_SUMMARY")
    print("请单独保存 summary.json 的文件 SHA-256", service.pin, flush=True)


def rehearse(home, seconds=0):
    require(type(seconds) is int and 0 <= seconds <= 86400, "DURATION")
    require(not home.exists(), "NEW_DIRECTORY_REQUIRED")
    with Service(home) as service:
        old = service.wait()
        for unplug, restore in (("DISCONNECT", "PORT_SWAP"), ("CAMERA_DISCONNECT", "NORMAL")):
            service.simulate(unplug)
            service.wait(ready=False)
            describe(service)
            service.simulate(restore)
            current = service.wait()
            require(current["epoch"] > old["epoch"], "RECONNECT")
            old = current
            describe(service)
        for params, expected in [
            ({"fault": "SCALE_DISCONNECT"}, "SERIAL_CHECK"),
            ({}, ""),
            ({"visual": "FRAME_GAP"}, "CAMERA_CHECK"),
            ({"package": "冰袋箱", "light": "晚间"}, ""),
        ]:
            item = next_parcel(service, **params)
            display(item)
            require(
                item["reason"] == expected and (item["state"] == "VERIFIED") == (not expected),
                "UNEXPECTED_OUTCOME",
            )
            # Replay the command, never the physical scan.
            active = service.status()
            require(
                service.submit(item["attempt"], boot=active["boot"], epoch=active["epoch"], **params)
                == item,
                "REPLAY_MISMATCH",
            )
        while time.monotonic() - service.start_time < seconds:
            require(
                not service.stopping.wait(min(15, max(0, seconds - time.monotonic() + service.start_time))),
                "STOPPED",
            )
            describe(service)
    log_pin(service)
    doc = verify_run(home, service.pin)
    require(
        doc["verified"] == doc["blocked"] == 2
        and doc["interrupted"] == 0
        and doc["recoveries"] >= 2
        and doc["elapsed_ms"] >= seconds * 1000,
        "DEMO_INCOMPLETE",
    )
    return doc


def _publish_status(service, feed):
    if feed is None:
        return nullcontext()
    from pilot.fleet_link import publish

    return publish(service, feed)


def interactive(home, serial=None, cameras=None, feed=None):
    if feed is not None:
        require(feed.is_absolute() and not str(feed).startswith("\\\\"), "LOCAL_FEED_REQUIRED")
        first, second = home.resolve(), feed.resolve()
        require(not first.is_relative_to(second) and not second.is_relative_to(first), "SEPARATE_FEED")
    with Service(home, serial, cameras) as service, _publish_status(service, feed):
        if feed is not None:
            print("已启用 ST-03 本机状态上报，目录", feed, flush=True)
        print("本机常驻监测已启动。输入 status 查状态、start 开新试验、stop 停止并生成报告。")
        print("只允许测试标签 OUT-0081。现场录像将保存在本机，工作台使用隔离的模拟订单。")
        if not service.real:
            print("模拟故障命令 device DISCONNECT，恢复命令 device NORMAL。")
        describe(service)
        while not service.stopping.is_set():
            try:
                tokens = input("ST-03 > ").strip().split()
            except EOFError:
                break
            if not tokens:
                continue
            action, *items = tokens
            try:
                if action == "stop" and not items:
                    break
                if action == "device" and len(items) == 1 and items[0] in SCENARIOS:
                    service.simulate(items[0])
                elif action == "ack" and len(items) == 1:
                    if _prompt("已核对中断记录并确认不会重复办理时按回车。"):
                        service.acknowledge(items[0])
                elif action == "start" and len(items) in (0, 1, 3):
                    command = items[0] if items else uuid4().hex
                    require(ID.fullmatch(command), "BAD_COMMAND")
                    snap = service.status()
                    package, light = items[1:] if len(items) == 3 else (PACKAGES[0], LIGHTS[0])
                    print("试验编号", command, "·", package, light, flush=True)
                    display(
                        service.submit(
                            command,
                            boot=snap["boot"],
                            epoch=snap["epoch"],
                            prompt=_prompt,
                            package=package,
                            light=light,
                        )
                    )
                elif action != "status" or items:
                    print("可用命令为 status、start、start 指令号 包装 光照、ack 中断编号、stop。")
            except ValueError as exc:
                print("未执行，请核实当前记录和设备状态。", _reason(exc))
                if service.stopping.is_set():
                    raise
            describe(service)
    log_pin(service)


def _reason(exc):
    value = str(exc)
    return (
        value
        if value.isascii() and value.replace("_", "").isalnum() and len(value) <= 48
        else "CHECK_LOCAL_RECORDS"
    )


def main():
    parser = argparse.ArgumentParser(description="ST-03 常驻服务，仅本机隔离试运行")
    parser.add_argument("mode", choices=("demo", "serve", "verify"), nargs="?", default="demo")
    parser.add_argument("--home", type=Path)
    parser.add_argument("--cameras", type=Path)
    parser.add_argument("--serial", type=Path)
    parser.add_argument("--feed", type=Path, help="独立的本机状态目录，仅用于 serve")
    parser.add_argument("--seconds", type=int)
    parser.add_argument("--sha256")
    args = parser.parse_args()
    try:
        require(args.mode == "serve" or not (args.serial or args.cameras or args.feed), "SERVE_ONLY")
        require(args.mode == "demo" or args.seconds is None, "DEMO_ONLY")
        require(args.mode == "verify" or args.sha256 is None, "VERIFY_ONLY")
        require(args.home is not None or args.mode == "demo", "HOME_REQUIRED")
        home = args.home or Path("artifacts/station-runs") / uuid4().hex
        for k in tuple(os.environ):
            if k.startswith(("CELERY_", "P2_REDIS_", "SHIP_BACKUP_DIR", "SHIP_WITNESS_DIR")):
                os.environ.pop(k)
        print("ST-03 · 模拟店铺 · 未开放生产。记录目录", home.absolute(), flush=True)
        if args.mode == "verify":
            doc = verify_run(home, (args.sha256 or "").lower())
            print(
                "日志核对通过。中断作业的残留文件须另行检查。已核验",
                doc["verified"],
                "拦截",
                doc["blocked"],
                "中断",
                doc["interrupted"],
                "待核对编号",
                doc["hold"] or "无",
            )
            return int(bool(doc["hold"]))
        if args.mode == "demo":
            rehearse(home, args.seconds or 0)
        else:
            print(
                "串口组", "真机" if args.serial else "模拟", "· 相机组", "真机" if args.cameras else "模拟"
            )
            interactive(home, _load(args.serial), _load(args.cameras), args.feed)
        return 0
    except KeyboardInterrupt:
        print("本次操作已中断。重启后请核对原记录。", file=sys.stderr)
        return 1
    except (
        Problem,
        ValueError,
        KeyError,
        AttributeError,
        TypeError,
        OSError,
        RuntimeError,
        sqlite3.Error,
    ) as exc:
        print("操作停止，请检查设备、配置、完整性或目录占用。", _reason(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

"""Foreground RC-02 commissioning. The only physical mode needs an explicit profile and consent."""

import argparse
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from core.common import decode, now, utc
from pilot import field_camera, field_serial, rc_capture
from pilot.field_record import HEX, read_file, require, store
from pilot.live_devices import Devices
from pilot.live_log import ID, directory
from pilot.net_wire import private_path
from pilot.rc_demo import rehearse
from pilot.rc_log import verify_run
from pilot.rc_review import ADVICE, help_for, snapshot
from pilot.rc_service import ReturnService

HINTS = {
    "NOT_EMPTY": "目录内已有其他资料。请选择本班原目录或一个全新的本机目录。",
    "NEW_DIRECTORY_REQUIRED": "演练目录已存在，请另用新目录。",
    "NO_BOOT": "首次初始化未完成。保留原目录，确认未办理后另建目录。",
    "WRONG_STATION": "这不是 RC-02 的记录。发货工位请使用 ST-03 入口。",
    "NET_DIRECTORY": "请使用本机普通目录，避开目录联接、网络共享和符号链接。",
    "CONFIG_CHANGED": "配置或输入模式发生变化，不能接续旧批次。先核对原目录和设备。",
    "REPORT_MISMATCH": "请检查批次与交班时独立保存的摘要。核验未通过时不得交班。",
    "WRONG_PIN": "请输入独立保存的 64 位文件摘要，不要使用报告内部字段。",
    "REVIEW_REQUIRED": "本工位有待核对试验。输入 status 查看编号，先核对实物、原片和签收情况。",
    "NO_HOLD": "待核对编号不符。请先输入 status 确认。",
    "REVIEW_DECISION": "处置方式仅支持 ISOLATED 或 RECONCILED。",
    "REVIEW_CHANGED": "复核页或预览内容已变动，保留目录并按原始记录复查。",
    "HISTORY_CHANGED": "历史交班与当前事件记录不一致，暂停交班并保留两份记录。",
    "OPERATOR_REQUIRED": "实物操作与设备标识只允许在本机交互窗口中使用。",
    "REVIEW_FILES": "复核页有缺失或额外文件。请保留原件，查清变动。",
    "IDEMPOTENCY_CONFLICT": "同一试验编号不允许改变参数，请先查原记录。",
    "INCOMPLETE_CONFIG": "实物试录要求串口和相机两份配置同时有效。",
    "UNSAFE_FILE": "文件缺失或路径不受支持。请核查工位目录和配置。",
    "BAD_COMMAND": "指令错误。试验编号须为 32 位小写十六进制字符。",
    "LOCKED": "该目录或设备组已由其他进程占用。请先关闭原窗口。",
    "CANCELLED": "未确认，已取消操作。",
    "SCENARIO": "不支持此故障场景。",
    "SIMULATION_ONLY": "实物模式不能注入模拟故障。",
    "INCOMPLETE_INSTALL": "安装组件不完整，先核对 1.1.1 安装文件。",
    **ADVICE,
}


def error(exc):
    code = getattr(exc, "code", None)
    if isinstance(exc, RuntimeError) and "本机工作台已打开" in str(exc):
        code = "LOCKED"
    if not code and isinstance(exc, (RuntimeError, ValueError)):
        code = str(exc)
    if not isinstance(code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{1,52}", code):
        code = type(exc).__name__
    print(
        "未完成", code, HINTS.get(code, "保留当前目录，核对设备配置、原始记录和磁盘空间。"), file=sys.stderr
    )


def clean(raw):
    return raw.strip().lstrip(chr(65279)).strip().strip('"')


def local(path):
    require(
        bool(str(path))
        and not any(part not in (".", "..") and part.endswith((" ", ".")) for part in path.parts),
        "NET_DIRECTORY",
    )
    return private_path(Path(os.path.normpath(path.absolute())))


def ask_path(text):
    value = clean(input(text + "　"))
    require(bool(value), "CANCELLED")
    return local(Path(value))


def configs(folder):
    path = local(folder)
    require(path.is_dir(), "INCOMPLETE_CONFIG")
    pair = []
    for key in ("serial", "cameras"):
        file = private_path(path / (key + ".json"))
        require(file.is_file(), "INCOMPLETE_CONFIG")
        doc = decode(read_file(file, 8192))
        require(type(doc) is dict, "INCOMPLETE_CONFIG")
        pair.append(doc)
    rc_capture.profile(*pair)
    return pair


def inventory(out, config=None, show=False):
    serial, cameras = configs(config) if config else (None, None)
    data = dict(
        station="RC-02",
        format="return-inventory/1",
        at=utc(now()),
        production_open=False,
        field_signed=False,
        acquired=False,
        matched=False,
        configured=bool(config),
        issues=[],
    )
    seen = []
    for name, reader in (("serial", field_serial.list_devices), ("cameras", field_camera.list_devices)):
        try:
            rows = reader()
        except Exception:
            data[name] = None
            data["issues"].append("INVENTORY_" + name.upper())
        else:
            seen.append(rows)
            data[name] = len(rows)
            if len(rows) < 2:
                data["issues"].append("MISSING_" + name.upper())
            if show:
                print("仅在本机核对标识，切勿转发或截图。", name, json.dumps(rows, ensure_ascii=False))
    if not config:
        data["issues"].append("NO_ROLE_CONFIG")
    elif len(seen) == 2:
        checker = Devices(serial, cameras, probe=lambda: tuple(seen))
        state = checker.poll()
        data["issues"].extend(state["issues"])
        data["matched"] = state["state"] == "VERIFYING" and not data["issues"]
    target = local(out)
    target.mkdir(parents=True, exist_ok=True)
    path = target / ("RC-02-" + uuid4().hex + ".json")
    store(path, data)
    print("本机串口候选", data["serial"], "视频候选", data["cameras"])
    print("仅清点连接，未打开设备、录制或签认。报告", path)
    for item in data["issues"]:
        print(
            item,
            dict(
                MISSING_SERIAL="扫码枪和秤需要两个可区分的串口。",
                MISSING_CAMERAS="俯拍和侧拍需要两路独立视频连接。",
                NO_ROLE_CONFIG="尚未加载岗位配置。",
            ).get(item, HINTS.get(item, "请检查驱动、权限及设备标识。")),
        )
    if data["matched"]:
        print("本次标识匹配。启动时仍须连续确认设备身份并人工核对方向。")
    return 0 if data["matched"] else 3


def describe(service):
    status = service.status()
    print(
        "RC-02",
        dict(
            READY="设备就绪", OFFLINE="设备掉线", VERIFYING="正在复核", STARTING="识别中", STOPPED="已停止"
        ).get(status["state"], "采集中"),
        "启动",
        status["boot"],
        "设备代次",
        status["epoch"],
        "重连",
        status["recoveries"],
        "次",
    )
    if status["issues"]:
        print("下次检查等待", status["retry_ms"], "毫秒", status["issues"], help_for(status["issues"]))
    if status["hold"]:
        print("暂停新作业，待核对编号", status["hold"])
    print("上一笔编号", *(status["last"] or ["无"]))


def _step(text):
    return not input(text + "　输入任意文字可取消。").strip()


def interactive(home, config=None):
    params = configs(config) if config else ()
    if config:
        require(sys.stdin.isatty(), "OPERATOR_REQUIRED")
        require(
            clean(input("实物模式。仅限获准测试工位。确认停单、允许本机留存录像后输入 RC-02　")) == "RC-02",
            "CANCELLED",
        )
    with ReturnService(home, *params) as service:
        print("实物输入" if config else "模拟输入", "· 隔离业务 · 拆包和验货为模拟 · 不退款")
        print("输入 status 查看状态，start 办理一笔，stop 停止并汇总。断线后等待自动重连。")
        print("异常处置完成后输入 ack 编号 ISOLATED 或 ack 编号 RECONCILED。")
        if not config:
            print("模拟故障可输入 device DISCONNECT，恢复输入 device NORMAL。")
        while not service.stopping.is_set():
            try:
                line = clean(input("RC-02 > ")).split()
            except (KeyboardInterrupt, EOFError):
                break
            try:
                if not line or line == ["status"]:
                    describe(service)
                elif line == ["stop"]:
                    break
                elif line[0] == "device" and len(line) == 2:
                    service.simulate(line[1])
                    describe(service)
                elif line[0] == "start" and len(line) in (1, 2):
                    state = service.status()
                    key = line[1] if len(line) == 2 else uuid4().hex
                    require(ID.fullmatch(key), "BAD_COMMAND")
                    if key not in service.journal.requests and not state["ready"]:
                        describe(service)
                        continue
                    print("本次编号", key, flush=True)
                    row = service.submit(key, boot=state["boot"], epoch=state["epoch"], prompt=_step)
                    if row["state"] == "VERIFIED":
                        print("原片与模拟签收已核验，净重", row["net_g"], "克，回执", row["receipt"])
                    else:
                        entry = service.journal.finished[key]
                        problems = [row["reason"]]
                        if entry["pin"]:
                            from pilot.rc_log import RECORD, unpack

                            problems = unpack(directory(home, key) / "attempt.json", entry["pin"], RECORD)[
                                "issues"
                            ]
                        print("未通过", problems, help_for(problems))
                    describe(service)
                elif line[0] == "ack" and len(line) == 3:
                    require(line[1] == service.status()["hold"], "NO_HOLD")
                    require(line[2] in ("ISOLATED", "RECONCILED"), "REVIEW_DECISION")
                    if (
                        clean(input("登记前请核对实物、原片与回执，确认不会重复办理。输入 YES 登记处置　"))
                        == "YES"
                    ):
                        service.acknowledge(line[1], line[2])
                        print("已登记处置。原单保留，不会重扫或补签。")
                else:
                    print("支持 status、start、start 试验编号、ack 编号 处置方式、stop。")
            except ValueError as exc:
                error(exc)
    require(bool(service.pin), "UNFINISHED_RUN")
    return service.pin


def main(root=None):
    parser = argparse.ArgumentParser(description="RC-02 退货试录与复核，仅隔离业务。")
    parser.add_argument(
        "mode",
        nargs="?",
        default="menu",
        choices=("menu", "demo", "serve", "verify", "history", "rebuild", "inspect"),
    )
    parser.add_argument("--home", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--pin")
    parser.add_argument("--show-ids", action="store_true")
    args = parser.parse_args()
    try:
        base = Path(root) if root else Path.cwd() / "artifacts" / "rc-02"
        mode = args.mode
        home = args.home
        config = args.config
        pin = args.pin
        for name in tuple(os.environ):
            if name.startswith(("CELERY_", "P2_REDIS_", "SHIP_BACKUP_DIR", "SHIP_WITNESS_DIR")):
                os.environ.pop(name)
        if mode == "menu":
            require(not any((home, config, pin, args.show_ids)), "BAD_COMMAND")
            print("RC-02 退货试运行　｜　只使用测试面单 IN-9016")
            print("1　六笔模拟演练　　2　复核已有记录　　3　本机设备清点")
            print("4　模拟值守　　　　5　实物试录与值守　6　核对历史交班")
            print("7　补建缺失的当班复核页　　　　　　　0　退出")
            choice = clean(input("选择编号　"))
            if choice in ("", "0"):
                return 0
            require(choice in ("1", "2", "3", "4", "5", "6", "7"), "BAD_COMMAND")
            mode = {
                "1": "demo",
                "2": "verify",
                "3": "inspect",
                "4": "serve",
                "5": "serve",
                "6": "history",
                "7": "rebuild",
            }[choice]
            if choice in ("3", "5"):
                value = clean(input("配置目录（含 serial.json 与 cameras.json）。清点数量可直接回车　"))
                if value:
                    config = local(Path(value))
                require(choice == "3" or config, "INCOMPLETE_CONFIG")
            if mode == "serve":
                value = clean(input("继续上次值守请输入原工位目录。直接回车新建试验　"))
                if value:
                    home = local(Path(value))
        require(not args.show_ids or mode == "inspect", "BAD_COMMAND")
        require(not pin or mode in ("verify", "history", "rebuild"), "BAD_COMMAND")
        require(not config or mode in ("serve", "inspect"), "BAD_COMMAND")
        if mode == "inspect":
            require(not args.show_ids or (sys.stdin.isatty() and sys.stdout.isatty()), "OPERATOR_REQUIRED")
            return inventory(home or base / "inventory", config, args.show_ids)
        if mode in ("verify", "history", "rebuild"):
            home = local(home) if home else ask_path("请输入包含 return-summary.json 的完整工位目录")
            pin = clean(pin or input("请输入交班时独立保存的摘要　")).lower()
            require(HEX.fullmatch(pin), "WRONG_PIN")
        else:
            home = local(
                home
                or base / "records" / (datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8])
            )
            print("工位记录目录", home, flush=True)
            print("扫码称重和录像", "实物" if config else "模拟", "· 仅本机隔离订单 · 不触发退款")
            pin = rehearse(home) if mode == "demo" else interactive(home, config)
            print("请另存汇总文件 SHA-256", pin, flush=True)
        doc = verify_run(home, pin, historical=mode == "history")
        if mode == "history":
            print("历史交班快照，仅核对当时结果。当前状态请用最新摘要另查。")
        print(
            "工位日志核对完成，模拟签收",
            doc["verified"],
            "拦截",
            doc["blocked"],
            "中断",
            doc["interrupted"],
        )
        print(
            "逐笔报告",
            snapshot(home, pin, create=mode not in ("verify", "history"), historical=mode == "history"),
        )
        if doc["hold"]:
            print("暂停新单，待核对编号", doc["hold"])
            return 1
        print("记录完整性已核对。交班前仍须逐笔复查，现场未签认。")
        return 0
    except (KeyboardInterrupt, EOFError):
        print("输入中断。重新进入原目录检查未完成的试验。")
        return 1
    except Exception as exc:
        error(exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())

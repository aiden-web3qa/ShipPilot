"""ST-03 isolated demo and verification only. Does not open physical hardware."""

import os
import sys
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from pilot import live, net_wire
from pilot.delivery_install import version


def expected_trial(doc):
    if not (
        doc["station"] == "ST-03"
        and doc["serial_simulated"] is True
        and doc["camera_simulated"] is True
        and not doc["field_signed"]
        and not doc["production_open"]
        and doc["verified"] == doc["blocked"] == 2
        and doc["attempts"] == 4
        and doc["recoveries"] >= 2
        and not doc["interrupted"]
        and not doc["hold"]
    ):
        return False
    rows = list(reversed(doc["rows"]))
    checks = [(r["state"], r["reason"], r["net_g"], bool(r["receipt"])) for r in rows]
    return (
        checks
        == [
            ("BLOCKED", "SERIAL_CHECK", None, False),
            ("VERIFIED", "", 1800, True),
            ("BLOCKED", "CAMERA_CHECK", None, False),
            ("VERIFIED", "", 1800, True),
        ]
        and len({r["attempt"] for r in rows}) == 4
        and rows[1]["receipt"] != rows[3]["receipt"]
    )


def run():
    if version()["current"] != "1.1.1":
        raise ValueError("version")
    for k in tuple(os.environ):
        if k.startswith(("CELERY_", "P2_REDIS_", "SHIP_BACKUP_DIR", "SHIP_WITNESS_DIR")) or k in (
            "P1_FFPROBE",
            "P1_PG_BIN",
        ):
            os.environ.pop(k)
    print("ST-03 发货工位 · 独立模拟业务 · 不连接设备或中央库")
    print("1　新建模拟试录，预期两笔拦截、两笔签收。")
    print("2　用独立保存的摘要复核一份完整的工位目录。")
    choice = input("选择 1 或 2，直接回车退出　").lstrip(chr(65279)).strip()
    if choice == "1":
        home = (
            Path(__file__).resolve().parent
            / "station-runs"
            / (datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid4().hex[:8])
        )
        net_wire.private_path(home)
        home.parent.mkdir(exist_ok=True)
        print("请保留整个目录，逐笔等待结果。", home, flush=True)
        if not expected_trial(live.rehearse(home)):
            print("试录结果与预设的四笔模拟场景不符，暂停交班。")
            return 1
        print("模拟试录及复验通过。请单独保存上方摘要用于换人核对。")
        return 0
    if choice == "2":
        folder = input("请输入含 summary.json 的完整工位目录　").strip().strip(chr(34))
        pin = input("请输入交班时另存的文件摘要　").strip().lower()
        if not folder or not net_wire.hexkey(pin, 64):
            raise ValueError("input")
        home = net_wire.private_path(Path(folder).absolute())
        doc = live.verify_run(home, pin)
        print(
            "记录完整性已核对。签收",
            doc["verified"],
            "拦截",
            doc["blocked"],
            "中断",
            doc["interrupted"],
            "待核对编号",
            doc["hold"] or "无",
        )
        if not expected_trial(doc):
            print("未满足四笔模拟试录验收条件。请核查试验类型、拦截原因与签收编号，暂停交接。")
            return 1
        print("本轮两笔正常签收、两次故障拦截，顺序、重量和编号核对通过。")
        return 0
    print("已取消，未创建试录。")
    return 1


def main():
    try:
        return run()
    except (EOFError, KeyboardInterrupt):
        print("输入已中断。核对原记录后再决定是否重做。")
        return 1
    except Exception as exc:
        print(
            "未完成。保留原目录，核对版本、权限、空间和摘要。请勿在失败目录上重跑。",
            type(exc).__name__,
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())

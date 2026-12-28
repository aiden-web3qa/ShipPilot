"""Enumerate supported connections. Never opens a stream or sends serial data."""

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from pilot import field_camera, field_serial
from pilot.delivery_install import version

ROLES = {"scanner": "扫码枪", "scale": "电子秤", "top": "俯拍主路", "side": "侧拍"}
HINTS = {
    "UNAVAILABLE": "枚举失败，请检查驱动、权限和运行组件",
    "MISSING": "未找到匹配连接，检查接线、供电及驱动",
    "TOO_FEW": "只有一个候选连接，两件设备至少需要两个独立连接，请核实接线和驱动",
    "UNASSIGNED": "发现候选连接，按实物标识配置岗位后重查",
    "DUPLICATE": "端口、相机或设备归属重复，请逐一断开核对",
    "INVALID": "配置不完整、占位标识或格式不受支持",
    "MATCH": "标识匹配，仍需实物校准、试录与复核",
}


def unique(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError("duplicate")
        result[k] = v
    return result


def read_config(folder, name):
    if not folder:
        return None
    path = folder / (name + ".json")
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 16384:
        raise ValueError("configuration")
    return json.loads(path.read_text("utf-8-sig"), object_pairs_hook=unique)


def scan(site, config=None, serials=field_serial.list_devices, cameras=field_camera.list_devices):
    if site not in ("ST-03", "RC-02"):
        raise ValueError("site")
    roles = {}
    counts = {}
    for name, keys, reader, validate in (
        ("serial", ("scanner", "scale"), serials, field_serial.validate_config),
        ("cameras", ("top", "side"), cameras, field_camera.validate_config),
    ):
        try:
            rows = reader()
            counts[name] = len(rows)
        except Exception:
            counts[name] = None
            roles.update(dict.fromkeys(keys, "UNAVAILABLE"))
            continue
        try:
            cfg = read_config(config, name)
            if config is not None:
                validate(cfg)
        except Exception:
            roles.update(dict.fromkeys(keys, "INVALID"))
            continue
        if cfg is None:
            status = "MISSING" if not rows else ("TOO_FEW" if len(rows) < len(keys) else "UNASSIGNED")
            roles.update(dict.fromkeys(keys, status))
            continue
        ports = []
        for k in keys:
            if name == "serial":
                found = [
                    x["port"].upper()
                    for x in rows
                    if all(x[f] == cfg[k][f] for f in ("vid", "pid", "serial"))
                ]
            else:
                found = [x.casefold() for x in rows if x.casefold() == cfg[k].casefold()]
            roles[k] = "MISSING" if not found else ("DUPLICATE" if len(found) > 1 else "MATCH")
            if len(found) == 1:
                ports.append(found[0])
        if len(ports) != len(set(ports)):
            roles.update(dict.fromkeys(keys, "DUPLICATE"))
    return dict(
        format="WH1-device-check/1",
        at=datetime.now(timezone.utc).isoformat(),
        station=site,
        counts=counts,
        roles=roles,
        explicit_config=config is not None,
        matched=all(x == "MATCH" for x in roles.values()),
        serial_opened=False,
        video_captured=False,
        field_signed=False,
        production_open=False,
        original_service_supported=site == "ST-03",
    )


def main():
    p = argparse.ArgumentParser(description="只清点设备候选连接。未连接业务环境。")
    p.add_argument("site", choices=["ST-03", "RC-02"])
    p.add_argument("--config", type=Path)
    args = p.parse_args()
    try:
        if version()["current"] != "1.1.1":
            raise ValueError("version")
        os.environ.pop("P1_FFPROBE", None)
        config = args.config
        if config is None and sys.stdin.isatty() and not os.environ.get("WH1_BATCH"):
            line = (
                input("已准备好本机配置时输入含 serial.json 与 cameras.json 的目录。直接回车只清点数量　")
                .strip()
                .lstrip(chr(65279))
                .strip()
                .strip(chr(34))
            )
            if line:
                config = Path(line)
        data = scan(args.site, config)
        print(
            args.site,
            "本机可识别串口数",
            data["counts"]["serial"],
            "USB 视频连接数",
            data["counts"]["cameras"],
        )
        for k, code in data["roles"].items():
            print(ROLES[k], HINTS[code])
        if args.site == "RC-02":
            print("退货工位目前仅支持模拟业务。清点不会开通原片服务。")
        folder = Path(__file__).resolve().parent / "inventory"
        folder.mkdir(exist_ok=True)
        target = folder / (
            args.site + "-" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:6] + ".json"
        )
        with target.open("x", encoding="utf8") as f:
            json.dump(data, f, indent=2)
        print("本机报告", target)
        print("未打开串口或摄像头，未验证实际画质、重量、岗位授权。")
        return 0 if data["matched"] else 3
    except Exception:
        print("清点未完成，请检查版本、配置与保存权限。", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

"""Private-runtime launcher. Load only the checked extension under pilot.* on spawn."""

import hashlib
import os
import sys
from pathlib import Path

import pilot

HERE = Path(__file__).resolve().parent
ENGINE = HERE / "engine"


def attach():
    expected = (HERE / "engine.sha256").read_text("ascii").splitlines()
    if ENGINE.is_symlink() or ENGINE.is_junction():
        raise ValueError("ENGINE")
    indexed = set()
    for line in expected:
        digest, name = line.split("  ")
        if not name.startswith("rc_") or not name.endswith(".py") or Path(name).name != name:
            raise ValueError("NAME")
        module = ENGINE / name
        if (
            not module.is_file()
            or module.is_symlink()
            or hashlib.sha256(module.read_bytes()).hexdigest() != digest
        ):
            raise ValueError("MISMATCH")
        indexed.add(name)
    if len(indexed) != 10 or {p.name for p in ENGINE.iterdir()} != indexed:
        raise ValueError("FILES")
    pilot.__path__.append(str(ENGINE))


def run():
    from pilot.delivery_install import version

    if version()["current"] != "1.1.1":
        print("请先验证发货留证 1.1.1 的安装版本。", file=sys.stderr)
        return 2
    for key in ("P1_PG_BIN", "P1_FFPROBE", "PYTHONPATH", "PYTHONHOME"):
        os.environ.pop(key, None)
    if sys.argv[1:] == ["--worker-check"]:
        from pilot import field_serial, rc_capture_serial

        try:
            field_serial._watchdog(
                {}, lambda message: False, None, target=rc_capture_serial._worker, timeout=30
            )
        except ValueError as exc:
            if str(exc) == "OPERATOR_CANCELLED":
                print("子进程通信通过。已在打开设备前取消。")
                return 0
        return 2
    from pilot.rc_station import main

    return main(HERE)


if __name__ in ("__main__", "__mp_main__"):
    try:
        attach()
    except (OSError, ValueError):
        print("扩展文件不完整或校验不符。请保留记录并重新核对工具包。", file=sys.stderr)
        sys.exit(2)
    if __name__ == "__main__":
        sys.exit(run())

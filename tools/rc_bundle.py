"""Stage the RC-02 runtime beside a verified, unmodified ShipPilot 1.1.1 install."""

import argparse
import hashlib
import shutil
from pathlib import Path


def stage(out):
    src = Path(__file__).resolve().parents[1]
    engine = out / "engine"
    engine.mkdir(parents=True, exist_ok=True)
    files = sorted((src / "pilot").glob("rc_*.py"))
    if len(files) != 10:
        raise ValueError("Incorrect engine inventory")
    checks = []
    for file in files:
        shutil.copyfile(file, engine / file.name)
        checks.append(hashlib.sha256(file.read_bytes()).hexdigest() + "  " + file.name)
    (out / "engine.sha256").write_text("\n".join(checks) + "\n", encoding="ascii")
    shutil.copyfile(src / "tools/rc_launcher.py", out / "rc_launcher.py")
    shutil.copyfile(src / "tools/RC02.cmd", out / "RC02.cmd")
    for key in ("serial", "cameras"):
        name = key + ".json"
        (out / "示例配置").mkdir(exist_ok=True)
        shutil.copyfile(src.parent / "WH1-双工位试运行" / "示例配置" / name, out / "示例配置" / name)
    print("RC-02 extension staged", len(files))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    stage(parser.parse_args().directory)

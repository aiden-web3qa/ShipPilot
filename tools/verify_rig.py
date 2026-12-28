"""Re-run the equipment lab. Separate fresh run evidence from packaged sample data."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree

from tools.verify2 import check_inventory


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--reports", type=Path, default=Path("artifacts"))
    parser.add_argument("--ui", action="store_true")
    parser.add_argument("--rig-only", action="store_true")
    args = parser.parse_args()
    root = args.reports.resolve()
    dest = root / "rig"
    dest.mkdir(parents=True, exist_ok=True)
    os.environ["RIG_REPORT"] = str(dest)
    os.environ["PYTHONUTF8"] = "1"
    for name in list(os.environ):
        if name.startswith(("CELERY_", "P2_REDIS_")):
            os.environ.pop(name)
    if args.ui and not os.environ.get("NODE_PATH"):
        for folder in (Path(".local/node_modules"), Path(sys.base_prefix).parent / "node/node_modules"):
            if (folder / "playwright/package.json").exists():
                os.environ["NODE_PATH"] = str(folder.resolve())
                break
    py = sys.executable

    def run(*cmd):
        print(">", *cmd, flush=True)
        subprocess.run(cmd, check=True)

    files = sorted(str(p) for p in Path("tests").glob("rig_*.py"))
    src = ["pilot", "tools", "edge", *files]
    run(py, "-m", "ruff", "format", "--check", *src)
    run(py, "-m", "ruff", "check", *src)
    run(py, "-m", "mypy", *src)
    if not args.rig_only:
        run(py, "-m", "tools.verify_shift", "--reports", str(root), *(["--ui"] if args.ui else []))
    else:
        run(py, "-m", "pip", "check")
        run(shutil.which("npm.cmd" if os.name == "nt" else "npm") or "npm", "run", "build")
    xml = dest / "rig.xml"
    run(py, "-m", "pytest", "-q", "--tb=short", *files, "--junitxml=" + str(xml))
    inventory = Path("tests/fixtures/acceptance-rig.json")
    check_inventory(xml, inventory)
    names = [e.attrib["name"] for e in ElementTree.parse(xml).iter("testcase")]
    if sorted(names) != sorted(json.loads(inventory.read_text("utf8"))):
        raise RuntimeError("Unexpected rig case inventory")

    run(py, "-m", "pilot.rig_series", "--verify", str(dest / "matrix/series.json"))
    run(py, "-m", "pilot", "--smoke")
    if args.ui:
        run(py, "-m", "pilot", "--rig-test")
    from pilot.verify_report import verify

    for name in ["station.json", "browser/export.json"] if args.ui else ["station.json"]:
        packet = json.loads((dest / name).read_bytes())
        pin = packet["fingerprint"]
        if name.startswith("browser/"):
            ui = json.loads((dest / "browser/result.json").read_bytes())
            if not ui["passed"] or not ui["notes"] or not all(row["ok"] for row in ui["notes"]):
                raise RuntimeError("Browser equipment checks incomplete")
            pin = ui["fingerprint"]
        print("PASS signed equipment report", name, verify(packet, pin))
    print("PASS rig", len(names), "with browser" if args.ui else "without browser")


if __name__ == "__main__":
    main()

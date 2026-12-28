"""Re-run the endurance lab. Separate fresh run evidence from packaged sample data."""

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
    parser.add_argument("--endurance-only", action="store_true")
    args = parser.parse_args()
    root = args.reports.resolve()
    dest = root / "endurance"
    dest.mkdir(parents=True, exist_ok=True)
    os.environ["ENDURANCE_REPORT"] = str(dest)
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

    files = sorted(str(p) for p in Path("tests").glob("endurance_*.py"))
    src = ["pilot", "tools", "edge", "ops/watch.py", *files]
    run(py, "-m", "ruff", "format", "--check", *src)
    run(py, "-m", "ruff", "check", *src)
    run(py, "-m", "mypy", *src)
    if not args.endurance_only:
        run(py, "-m", "tools.verify_rig", "--reports", str(root), *(["--ui"] if args.ui else []))
    else:
        run(py, "-m", "pip", "check")
        run(shutil.which("npm.cmd" if os.name == "nt" else "npm") or "npm", "run", "build")
    xml = dest / "endurance.xml"
    run(py, "-m", "pytest", "-q", "--tb=short", *files, "--junitxml=" + str(xml))
    inventory = Path("tests/fixtures/acceptance-endurance.json")
    check_inventory(xml, inventory)
    names = [e.attrib["name"] for e in ElementTree.parse(xml).iter("testcase")]
    if sorted(names) != sorted(json.loads(inventory.read_text("utf8"))):
        raise RuntimeError("Unexpected endurance case inventory")

    from pilot import endurance_model, endurance_samples

    for station in ("ST-03", "RC-02"):
        for scenario in endurance_model.SCENARIOS:
            trial = endurance_model.verify(dest / "model" / station / scenario)
            if trial["passed"] != (scenario in ("NORMAL", "FLAPPING")):
                raise RuntimeError("Unexpected scenario outcome")
        folder = dest / "samples" / station / "NORMAL"
        imported = endurance_samples.check(
            station, folder / "offline.csv", folder / "recovery.csv", folder / "link.csv"
        )
        if (
            not imported["passed"]
            or imported["metrics"] != json.loads((folder / "report.json").read_bytes())["metrics"]
        ):
            raise RuntimeError("Unexpected sample replay")
    print("PASS model and sample replay")
    run(py, "-m", "pilot", "--smoke")
    if args.ui:
        run(py, "-m", "pilot", "--endurance-test")
    from pilot.verify_report import verify

    for name in ["station.json", "browser/export.json"] if args.ui else ["station.json"]:
        packet = json.loads((dest / name).read_bytes())
        pin = packet["fingerprint"]
        if name.startswith("browser/"):
            ui = json.loads((dest / "browser/result.json").read_bytes())
            if not ui["passed"] or not ui["notes"] or not all(row["ok"] for row in ui["notes"]):
                raise RuntimeError("Browser endurance checks incomplete")
            pin = ui["fingerprint"]
        print("PASS signed endurance report", name, verify(packet, pin))
    print("PASS endurance", len(names), "with browser" if args.ui else "without browser")


if __name__ == "__main__":
    main()

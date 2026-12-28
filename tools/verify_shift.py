"""Re-run the first-shift lab. Separate fresh run evidence from packaged sample data."""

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
    parser.add_argument("--shift-only", action="store_true")
    args = parser.parse_args()
    root = args.reports.resolve()
    dest = root / "shift"
    dest.mkdir(parents=True, exist_ok=True)
    os.environ["SHIFT_REPORT"] = str(dest)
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

    files = sorted(str(p) for p in Path("tests").glob("shift_*.py"))
    src = ["pilot", "tools", "edge", *files]
    run(py, "-m", "ruff", "format", "--check", *src)
    run(py, "-m", "ruff", "check", *src)
    run(py, "-m", "mypy", *src)
    if not args.shift_only:
        run(py, "-m", "tools.verify_pilot", "--reports", str(root), *(["--ui"] if args.ui else []))
    else:
        run(py, "-m", "pip", "check")
        run(shutil.which("npm.cmd" if os.name == "nt" else "npm") or "npm", "run", "build")
    xml = dest / "shift.xml"
    run(py, "-m", "pytest", "-q", "--tb=short", *files, "--junitxml=" + str(xml))
    inventory = Path("tests/fixtures/acceptance-shift.json")
    check_inventory(xml, inventory)
    names = [e.attrib["name"] for e in ElementTree.parse(xml).iter("testcase")]
    if sorted(names) != sorted(json.loads(inventory.read_text("utf8"))):
        raise RuntimeError("Unexpected shift case inventory")
    run(py, "-m", "pilot.shift_chain", "--verify", str(dest / "chain.json"))
    run(py, "-m", "pilot", "--smoke")
    if args.ui:
        run(py, "-m", "pilot", "--shift-test")

    from pilot.shift_api import load_archive
    from pilot.verify_report import verify

    print("PASS bundled example", load_archive()["sha256"])
    for name in ["watch.json", "browser/export.json"] if args.ui else ["watch.json"]:
        packet = json.loads((dest / name).read_bytes())
        pin = packet["fingerprint"]
        if name.startswith("browser/"):
            browser = json.loads((dest / "browser/result.json").read_bytes())
            if not browser["passed"] or not browser["notes"] or not all(x["ok"] for x in browser["notes"]):
                raise RuntimeError("Browser shift checks incomplete")
            pin = browser["fingerprint"]
        print("PASS signed shift", name, verify(packet, pin))
    print("PASS first shift", len(names), "with browser" if args.ui else "without browser")


if __name__ == "__main__":
    main()

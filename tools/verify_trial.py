"""Re-run the trial lab. Separate fresh run evidence from packaged sample data."""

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
    parser.add_argument("--trial-only", action="store_true")
    args = parser.parse_args()
    root = args.reports.resolve()
    dest = root / "trial"
    dest.mkdir(parents=True, exist_ok=True)
    os.environ["TRIAL_REPORT"] = str(dest)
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

    files = sorted(str(p) for p in Path("tests").glob("trial_*.py"))
    if not files:
        raise RuntimeError("Missing trial tests")
    src = [
        "pilot",
        "tools",
        "lab",
        "edge",
        "ops/watch.py",
        "phase2/api.py",
        "phase2/runtime.py",
        "phase3/runtime.py",
        *files,
    ]
    run(py, "-m", "ruff", "format", "--check", *src)
    run(py, "-m", "ruff", "check", *src)
    run(py, "-m", "mypy", *src)
    if not args.trial_only:
        run(py, "-m", "tools.verify_switch", "--reports", str(root), *(["--ui"] if args.ui else []))
    else:
        run(py, "-m", "pip", "check")
        run(shutil.which("npm.cmd" if os.name == "nt" else "npm") or "npm", "run", "build")
    xml = dest / "trial.xml"
    run(py, "-m", "pytest", "-q", "--tb=short", *files, "--junitxml=" + str(xml))
    inventory = Path("tests/fixtures/acceptance-trial.json")
    check_inventory(xml, inventory)
    names = [e.attrib["name"] for e in ElementTree.parse(xml).iter("testcase")]
    if len(names) != len(set(names)) or sorted(names) != sorted(json.loads(inventory.read_text("utf8"))):
        raise RuntimeError("Unexpected trial case inventory")

    verified = verify_reports(dest)
    print("PASS trial signed flow", len(verified))
    run(py, "-m", "pilot", "--smoke")

    if args.ui:
        run(py, "-m", "pilot", "--trial-test")
        print("PASS trial browser checks", verify_browser(dest))
    print("PASS trial", len(names), "with browser" if args.ui else "without browser")


def _closed(packet, pin):
    from pilot.verify_report import verify

    signature = verify(packet, pin)
    doc = packet["report"]
    if not (
        doc["format"] == "trial/1"
        and doc["simulated"] is True
        and doc["production_open"] is False
        and doc["field_signed"] is False
        and doc["batch"]["status"] == "CLOSED"
    ):
        raise RuntimeError("Expected a closed, simulated trial")
    return {"fingerprint": pin, "sha256": signature}


def verify_reports(dest):
    pin = json.loads((dest / "flow/pin.json").read_bytes())["fingerprint"]
    packet = json.loads((dest / "flow/closed.json").read_bytes())
    return {"flow/closed.json": _closed(packet, pin)}


def verify_browser_result(data, packet):
    expected = json.loads(Path("tests/fixtures/trial-browser.json").read_bytes())
    names = data["notes"]
    if not (
        data["group"] == "trial"
        and data["passed"] is True
        and data["simulated"] is True
        and data["http"] == []
        and data["errors"] == []
        and names
        and len(names) == len(set(names))
        and sorted(names) == sorted(expected)
        and data["expected"] == [[409, "/trial/actions"]]
    ):
        raise RuntimeError("Incomplete trial browser checks")
    states = ("plan", "approval", "shift", "closed")
    widths = (320, 360, 768, 1024, 1360)
    layouts = data["layouts"]
    if not (
        len(layouts) == len(states) * len(widths)
        and all(row["overflow"] <= 1 for row in layouts)
        and {(r["p"], r["width"]) for r in layouts} == {(p, w) for p in states for w in widths}
    ):
        raise RuntimeError("Incomplete trial layouts")
    return _closed(packet, data["fingerprint"])


def verify_browser(dest):
    d = dest / "browser/trial"
    data = json.loads((d / "result.json").read_bytes())
    verify_browser_result(data, json.loads((d / "export.json").read_bytes()))
    return len(data["notes"])


if __name__ == "__main__":
    main()

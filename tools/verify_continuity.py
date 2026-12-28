"""Re-run the continuity lab. Separate fresh run evidence from packaged sample data."""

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
    parser.add_argument("--continuity-only", action="store_true")
    args = parser.parse_args()
    root = args.reports.resolve()
    dest = root / "continuity"
    dest.mkdir(parents=True, exist_ok=True)
    os.environ["CONTINUITY_REPORT"] = str(dest)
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

    files = sorted(str(p) for p in Path("tests").glob("continuity_*.py"))
    src = ["pilot", "tools", "lab", "edge", "ops/watch.py", "tests/h06_examples.py", *files]
    run(py, "-m", "ruff", "format", "--check", *src)
    run(py, "-m", "ruff", "check", *src)
    run(py, "-m", "mypy", *src)
    if not args.continuity_only:
        run(py, "-m", "tools.verify_storage", "--reports", str(root), *(["--ui"] if args.ui else []))
    else:
        run(py, "-m", "pip", "check")
        run(shutil.which("npm.cmd" if os.name == "nt" else "npm") or "npm", "run", "build")
    xml = dest / "continuity.xml"
    run(py, "-m", "pytest", "-q", "--tb=short", *files, "--junitxml=" + str(xml))
    inventory = Path("tests/fixtures/acceptance-continuity.json")
    check_inventory(xml, inventory)
    names = [e.attrib["name"] for e in ElementTree.parse(xml).iter("testcase")]
    if sorted(names) != sorted(json.loads(inventory.read_text("utf8"))):
        raise RuntimeError("Unexpected continuity case inventory")

    verify_reports(dest)
    run(py, "-m", "pilot", "--smoke")

    if args.ui:
        run(py, "-m", "pilot", "--continuity-test")
        print("PASS continuity browser checks", verify_browser(dest))
    print("PASS continuity", len(names), "with browser" if args.ui else "without browser")


def verify_reports(dest):
    from pilot.verify_report import verify

    folder = dest / "flow"
    pin = json.loads((folder / "pin.json").read_bytes())["fingerprint"]
    signed = {}
    for name in ("matched", "missing", "restricted"):
        path = folder / (name + ".json")
        packet = json.loads(path.read_bytes())
        signed[path.relative_to(dest).as_posix()] = dict(fingerprint=pin, sha256=verify(packet, pin))
        doc = packet["report"]
        if name == "matched" and not (
            doc["consistent"]
            and doc["current"]
            and doc["anchored"]
            and not doc["differences"]
            and doc["counts"]["receipts"] == 2
            and all(x["checked"] == x["total"] == 1 for x in doc["samples"])
        ):
            raise RuntimeError("INCOMPLETE_SAMPLE")
        if name == "missing" and not (
            len(doc["lost_receipts"]) == 2 and set(doc["blocked_stations"]) == {"ST-03", "RC-02"}
        ):
            raise RuntimeError("UNEXPECTED_LOSS")
        if name == "restricted" and not (
            doc["replay"]["holds"] == 1 and not doc["current"] and not doc["lost_receipts"]
        ):
            raise RuntimeError("HOLD_MISSING")
    path = folder / "scenarios.json"
    packet = json.loads(path.read_bytes())
    scenario_pin = json.loads((folder / "scenarios-pin.json").read_bytes())["fingerprint"]
    signed[path.relative_to(dest).as_posix()] = dict(
        fingerprint=scenario_pin, sha256=verify(packet, scenario_pin)
    )
    doc = packet["report"]
    if not (
        doc["current"]
        and doc["consistent"]
        and doc["anchored"]
        and not doc["differences"]
        and doc["counts"]["receipts"] == 5
        and len({x["export_id"] for x in doc["scenarios"]}) == 4
        and all(x["candidates"] == 1 and x["status"] == "READY" for x in doc["scenarios"])
    ):
        raise RuntimeError("INCOMPLETE_REPRODUCTION")
    return signed


def verify_browser(dest):
    from pilot.verify_report import verify

    payload = json.loads((dest / "browser/continuity/result.json").read_bytes())
    names = payload["notes"]
    expected = json.loads(Path("tests/fixtures/continuity-browser.json").read_text("utf8"))
    if not (
        payload["group"] == "continuity"
        and payload["passed"]
        and payload["simulated"]
        and not payload["http"]
        and not payload["errors"]
        and sorted(names) == sorted(expected)
        and len(names) == len(set(names))
    ):
        raise RuntimeError("Incomplete continuity browser checks")
    layouts = payload["layouts"]
    if len(layouts) != 15 or any(r["overflow"] > 1 for r in layouts):
        raise RuntimeError("Incomplete continuity layouts")
    verify(json.loads((dest / "browser/continuity/export.json").read_bytes()), payload["fingerprint"])
    return len(names)


if __name__ == "__main__":
    main()

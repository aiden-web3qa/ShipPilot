"""Re-run the workbench lab. Separate fresh run evidence from packaged sample data."""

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
    parser.add_argument("--workbench-only", action="store_true")
    args = parser.parse_args()
    root = args.reports.resolve()
    dest = root / "workbench"
    dest.mkdir(parents=True, exist_ok=True)
    os.environ["WORKBENCH_REPORT"] = str(dest)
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

    files = sorted(str(p) for p in Path("tests").glob("workbench_*.py"))
    src = ["pilot", "tools", "lab", "edge", "ops/watch.py", *files]
    run(py, "-m", "ruff", "format", "--check", *src)
    run(py, "-m", "ruff", "check", *src)
    run(py, "-m", "mypy", *src)
    if not args.workbench_only:
        run(py, "-m", "tools.verify_appeal", "--reports", str(root), *(["--ui"] if args.ui else []))
    else:
        run(py, "-m", "pip", "check")
        run(shutil.which("npm.cmd" if os.name == "nt" else "npm") or "npm", "run", "build")
    xml = dest / "workbench.xml"
    run(py, "-m", "pytest", "-q", "--tb=short", *files, "--junitxml=" + str(xml))
    inventory = Path("tests/fixtures/acceptance-workbench.json")
    check_inventory(xml, inventory)
    names = [e.attrib["name"] for e in ElementTree.parse(xml).iter("testcase")]
    if sorted(names) != sorted(json.loads(inventory.read_text("utf8"))):
        raise RuntimeError("Unexpected workbench case inventory")

    run(py, "-m", "pilot", "--smoke")

    if args.ui:
        for name in ("floor", "cases", "manage", "handoff", "layout"):
            run(py, "-m", "pilot", "--workbench-test", name)
        print("PASS workbench browser checks", verify_browser(dest))
    print("PASS workbench", len(names), "with browser" if args.ui else "without browser")


def verify_browser(dest):
    counts = {}
    expected_counts = {"floor": 11, "cases": 16, "manage": 12, "handoff": 27, "layout": 25}
    for group in expected_counts:
        payload = json.loads((dest / "browser" / group / "result.json").read_bytes())
        steps = payload["notes"]
        if not (
            payload["group"] == group
            and payload["passed"]
            and payload["simulated"]
            and not payload["http"]
            and not payload["errors"]
            and len(steps) == expected_counts[group]
            and len(set(steps)) == len(steps)
        ):
            raise RuntimeError(f"Failed UI checks: {group}")
        counts[group] = len(steps)
    combos = {(r["d"], r["p"], r["width"]) for r in payload["layouts"] if r["overflow"] <= 1}
    expected = {
        "shipping": ["capture", "archive"],
        "returns": ["capture", "archive", "inspect"],
        "service": ["intake", "docket", "appeal"],
        "risk": ["triage", "assist", "binding"],
        "manage": ["overview", "stations", "access", "control", "audit"],
    }
    if combos != {(d, p, w) for d in expected for p in expected[d] for w in (1360, 1024, 768, 360, 320)}:
        raise RuntimeError("Incomplete product layouts")
    return counts


if __name__ == "__main__":
    main()

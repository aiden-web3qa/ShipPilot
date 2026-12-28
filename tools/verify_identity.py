"""Re-run the identity lab. Separate fresh run evidence from packaged sample data."""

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
    parser.add_argument("--identity-only", action="store_true")
    args = parser.parse_args()
    root = args.reports.resolve()
    dest = root / "identity"
    dest.mkdir(parents=True, exist_ok=True)
    os.environ["IDENTITY_REPORT"] = str(dest)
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

    files = sorted(str(p) for p in Path("tests").glob("identity_*.py"))
    src = ["pilot", "tools", "lab", "edge", "ops/watch.py", *files]
    run(py, "-m", "ruff", "format", "--check", *src)
    run(py, "-m", "ruff", "check", *src)
    run(py, "-m", "mypy", *src)
    if not args.identity_only:
        run(py, "-m", "tools.verify_workbench", "--reports", str(root), *(["--ui"] if args.ui else []))
    else:
        run(py, "-m", "pip", "check")
        run(shutil.which("npm.cmd" if os.name == "nt" else "npm") or "npm", "run", "build")
    xml = dest / "identity.xml"
    run(py, "-m", "pytest", "-q", "--tb=short", *files, "--junitxml=" + str(xml))
    inventory = Path("tests/fixtures/acceptance-identity.json")
    check_inventory(xml, inventory)
    names = [e.attrib["name"] for e in ElementTree.parse(xml).iter("testcase")]
    if sorted(names) != sorted(json.loads(inventory.read_text("utf8"))):
        raise RuntimeError("Unexpected identity case inventory")

    run(py, "-m", "pilot", "--smoke")

    if args.ui:
        run(py, "-m", "pilot", "--identity-test")
        print("PASS identity browser checks", verify_browser(dest))
    print("PASS identity", len(names), "with browser" if args.ui else "without browser")


def verify_browser(dest):
    payload = json.loads((dest / "browser/identity/result.json").read_bytes())
    names = payload["notes"]
    expected = json.loads(Path("tests/fixtures/identity-browser.json").read_text("utf8"))
    if not (
        payload["group"] == "identity"
        and payload["passed"]
        and payload["simulated"]
        and not payload["http"]
        and not payload["errors"]
        and sorted(names) == sorted(expected)
        and len(names) == len(set(names))
    ):
        raise RuntimeError("Incomplete identity browser checks")
    layouts = payload["layouts"]
    if len(layouts) != 35 or any(r["overflow"] > 1 for r in layouts):
        raise RuntimeError("Incomplete identity layouts")
    return len(names)


if __name__ == "__main__":
    main()

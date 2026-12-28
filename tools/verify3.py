"""Run the phase-three suite with optional phase-one and phase-two regressions."""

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
    ap = argparse.ArgumentParser()
    ap.add_argument("--reports", type=Path, default=Path("artifacts"))
    ap.add_argument("--ui", action="store_true")
    ap.add_argument("--phase3-only", action="store_true")
    args = ap.parse_args()
    root = args.reports.resolve()
    output = root / "p3"
    output.mkdir(exist_ok=True, parents=True)
    py = sys.executable
    os.environ["PYTHONUTF8"] = "1"
    os.environ["P3_REPORT"] = str(output)
    # Simulations must never publish to a broker inherited from the host.
    for k in (
        "P2_REDIS_URL",
        "CELERY_BROKER_URL",
        "CELERY_BROKER_READ_URL",
        "CELERY_BROKER_WRITE_URL",
        "CELERY_CONFIG_MODULE",
        "CELERY_RESULT_BACKEND",
    ):
        os.environ.pop(k, None)
    if args.ui and not os.environ.get("NODE_PATH"):
        for d in (Path(".local/node_modules"), Path(sys.base_prefix).parent / "node/node_modules"):
            if (d / "playwright/package.json").exists():
                os.environ["NODE_PATH"] = str(d.resolve())
                break

    def run(*cmd):
        print(">", *cmd, flush=True)
        subprocess.run(cmd, check=True)

    run(py, "-m", "pip", "check")
    tests = sorted(str(p) for p in Path("tests").glob("p3_*.py"))
    for command in (["format", "--check"], ["check"]):
        run(py, "-m", "ruff", *command, "phase3", "tools", *tests)
    run(py, "-m", "mypy", "phase3", "tools", *tests)
    if not args.phase3_only:
        run(py, "-m", "tools.verify2", "--reports", str(root), *(["--ui"] if args.ui else []))
    else:
        run(shutil.which("npm.cmd" if os.name == "nt" else "npm") or "npm", "run", "build")
    report = output / "phase3.xml"
    run(py, "-m", "pytest", "-q", "--tb=short", *tests, "--junitxml=" + str(report))
    expected = Path("tests/fixtures/acceptance-p3.json")
    check_inventory(report, expected)
    names = [x.attrib["name"] for x in ElementTree.parse(report).iter("testcase")]
    if sorted(names) != sorted(json.loads(expected.read_text("utf8"))):
        raise RuntimeError("Update the test manifest after checking phase 3 inventory.")
    run(py, "-m", "phase3", "--smoke")
    if args.ui:
        run(py, "-m", "phase3", "--ui-test")
    print("PASS phase 3", "with browser" if args.ui else "without browser", flush=True)


if __name__ == "__main__":
    main()

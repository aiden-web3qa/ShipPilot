"""Run the pilot rehearsal with the three previous phases."""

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
    ap.add_argument("--pilot-only", action="store_true")
    args = ap.parse_args()
    root = args.reports.resolve()
    output = root / "pilot"
    output.mkdir(exist_ok=True, parents=True)
    py = sys.executable
    os.environ["PYTHONUTF8"] = "1"
    os.environ["PILOT_REPORT"] = str(output)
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
    tests = sorted(str(p) for p in Path("tests").glob("pilot_*.py"))
    for command in (["format", "--check"], ["check"]):
        run(py, "-m", "ruff", *command, "pilot", "tools", *tests)
    run(py, "-m", "mypy", "pilot", "tools", *tests)
    if not args.pilot_only:
        run(py, "-m", "tools.verify3", "--reports", str(root), *(["--ui"] if args.ui else []))
    else:
        run(shutil.which("npm.cmd" if os.name == "nt" else "npm") or "npm", "run", "build")
    report = output / "pilot.xml"
    run(py, "-m", "pytest", "-q", "--tb=short", *tests, "--junitxml=" + str(report))
    expected = Path("tests/fixtures/acceptance-pilot.json")
    check_inventory(report, expected)
    names = [x.attrib["name"] for x in ElementTree.parse(report).iter("testcase")]
    if sorted(names) != sorted(json.loads(expected.read_text("utf8"))):
        raise RuntimeError("Update the test manifest after checking pilot inventory.")
    run(py, "-m", "pilot", "--smoke")
    if args.ui:
        run(py, "-m", "pilot", "--ui-test")
        run(py, "-m", "pilot", "--station-test")
    from pilot.verify_report import verify

    for name in ["gate.json", "browser/export.json", "station/batch.json"] if args.ui else ["gate.json"]:
        data = json.loads((output / name).read_text("utf8"))
        print("PASS signed export", name, verify(data, data["fingerprint"]))
    print("PASS pilot", "with browser" if args.ui else "without browser", flush=True)


if __name__ == "__main__":
    main()

"""Explicit phase-two inventory plus the unchanged phase-one acceptance entry point."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree

EXTRA = ["tests/review_contention.py", "tests/recovery_matrix.py", "tests/trace_matrix.py"]


def check_inventory(report, inventory):
    cases = list(ElementTree.parse(report).iter("testcase"))
    names = [x.attrib["name"] for x in cases]
    expected = json.loads(inventory.read_text("utf8"))
    missing = sorted(set(expected) - set(names))
    if (
        not expected
        or missing
        or any(any(x.find(k) is not None for k in ("skipped", "failure", "error")) for x in cases)
    ):
        raise RuntimeError(f"Incomplete acceptance inventory {inventory}: {missing}")
    print("PASS inventory", inventory.name, len(names), flush=True)
    return len(names)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reports", type=Path, default=Path("artifacts"))
    ap.add_argument("--ui", action="store_true")
    ap.add_argument("--phase2-only", action="store_true")
    args = ap.parse_args()
    root = args.reports.resolve()
    output = root / "p2"
    output.mkdir(exist_ok=True, parents=True)
    py = sys.executable
    os.environ["PYTHONUTF8"] = "1"
    os.environ["P2_REPORT"] = str(output)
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
    run(py, "-m", "ruff", "format", "--check", "phase2", "tools", "tests")
    run(py, "-m", "ruff", "check", "phase2", "tools", "tests")
    run(py, "-m", "mypy", "phase2", "tools", *sorted(str(p) for p in Path("tests").glob("p2_*.py")))
    if not args.phase2_only:
        run(
            py,
            "-m",
            "tools.verify",
            "--trace",
            "--delivery",
            "--media",
            "--reports",
            str(root / "regression"),
            *(["--ui"] if args.ui else []),
        )
        extra = root / "extra30"
        extra.mkdir(exist_ok=True)
        os.environ["P1_EXTRA_REPORT"] = os.environ["P1_REPORT_30"] = str(extra)
        run(py, "-m", "pytest", "-q", "--tb=short", *EXTRA, "--junitxml=" + str(extra / "extended.xml"))
        check_inventory(extra / "extended.xml", Path("tests/fixtures/acceptance-extra30.json"))
    else:
        run(shutil.which("npm.cmd" if os.name == "nt" else "npm") or "npm", "run", "build")
    tests = sorted(str(p) for p in Path("tests").glob("p2_*.py"))
    report = output / "phase2.xml"
    run(py, "-m", "pytest", "-q", "--tb=short", *tests, "--junitxml=" + str(report))
    check_inventory(report, Path("tests/fixtures/acceptance-p2.json"))
    if args.ui:
        run(py, "-m", "phase2", "--ui-test")
    run(py, "-m", "phase2", "--smoke")
    print("PASS phase 2", "with browser" if args.ui else "without browser", flush=True)


if __name__ == "__main__":
    main()

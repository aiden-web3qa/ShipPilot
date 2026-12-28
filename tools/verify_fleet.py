"""Run the WH1 fleet simulation and check 2,014 prior cases by their full pytest names."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree as ET

from tools.verify_field import named, station
from tools.verify_live import PREVIOUS, live
from tools.verify_readiness import environment, suite

BASE = Path("docs/evidence-live/tests")
FIXTURES = Path("tests/fixtures")
HISTORY = (*PREVIOUS, "live")


@contextmanager
def isolated():
    # Windows initdb can fail at pg_wal/archive_status under a long sandbox TEMP.
    # Use a private, short root only in this process and its test children.
    keys = ("TEMP", "TMP", "TMPDIR", "SHIP_ST03_FEED")
    saved = {key: os.environ.get(key) for key in keys}
    with tempfile.TemporaryDirectory(dir=Path.cwd(), prefix=".qa-") as temp:
        try:
            os.environ.update(TEMP=temp, TMP=temp, TMPDIR=temp)
            os.environ.pop("SHIP_ST03_FEED", None)
            yield
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def check_history():
    prior = [case for group in HISTORY for case in named(BASE / (group + ".xml"))]
    if (
        len(HISTORY) != 19
        or set(HISTORY) != {p.stem for p in BASE.glob("*.xml")}
        or len(prior) != 2014
        or len(set(prior)) != len(prior)
    ):
        raise RuntimeError("Prior test inventory changed")


def verify_cases(root, name):
    path = root / name / (name + ".xml")
    expected = (
        sorted(json.loads((FIXTURES / "acceptance-fleet.json").read_bytes()))
        if name == "fleet"
        else named(BASE / (name + ".xml"))
    )
    cases = named(path)
    report = ET.parse(path)
    groups = list(report.iter("testsuite"))
    if (
        not cases
        or cases != expected
        or len(set(cases)) != len(cases)
        or len(groups) != 1
        or int(groups[0].attrib["tests"]) != len(cases)
        or any(int(groups[0].attrib[k]) for k in ("failures", "errors", "skipped"))
        or any(e.tag in {"failure", "error", "skipped"} for e in report.iter())
    ):
        raise RuntimeError("Missing, duplicated or unsuccessful tests in " + name)
    print("PASS inventory", name, len(cases), flush=True)


def fleet(dest):
    files = sorted(p.as_posix() for p in Path("tests").glob("fleet_*.py"))
    if not files:
        raise RuntimeError("Missing fleet test modules")
    dest.mkdir(parents=True, exist_ok=False)
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--tb=short",
            *files,
            "--junitxml=" + str(dest / "fleet.xml"),
        ],
        check=True,
        env={**environment(), "FLEET_REPORT": str(dest)},
    )


def validate_ui(data):
    expected = json.loads((FIXTURES / "fleet-browser.json").read_bytes())
    layouts = data["layouts"]
    if not (
        data["group"] == "fleet"
        and data["passed"] is True
        and data["simulated"] is True
        and data["errors"] == []
        and data["http"] == []
        and data["expected"] == [[409, "/fleet/actions"]]
        and sorted(data["notes"]) == sorted(expected)
        and len(expected) == len(set(expected)) == 63
        and len(layouts) == 8
        and {(r["p"], r["width"]) for r in layouts}
        == {(page, width) for page in ("board", "alerts") for width in (1360, 768, 360, 320)}
        and all(type(r["overflow"]) in (int, float) and 0 <= r["overflow"] <= 1 for r in layouts)
    ):
        raise RuntimeError("Incomplete fleet browser exercise")
    print("PASS fleet browser", len(expected), "layouts", len(layouts), flush=True)


def browser(dest):
    dest.mkdir(parents=True, exist_ok=True)
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm") or "npm"
    env = {**environment(), "FLEET_REPORT": str(dest)}
    if not env.get("NODE_PATH") and Path(".local/node_modules").is_dir():
        env["NODE_PATH"] = str(Path(".local/node_modules").resolve())
    subprocess.run([npm, "run", "build"], check=True, env=env)
    subprocess.run([sys.executable, "-m", "pilot", "--fleet-test"], check=True, env=env)
    validate_ui(json.loads((dest / "browser/result.json").read_bytes()))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--reports", type=Path)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--suite", choices=(*HISTORY, "fleet"))
    mode.add_argument("--browser-only", action="store_true")
    ap.add_argument("--ui", action="store_true", help="Also run the supervisor fleet UI checks")
    args = ap.parse_args()
    root = (args.reports or Path("artifacts") / datetime.now().strftime("fleet-%Y%m%d-%H%M%S")).resolve()
    dest = root / "fleet"
    selected = [] if args.browser_only else [args.suite] if args.suite else [*HISTORY, "fleet"]
    ui = args.ui or args.browser_only
    if any((root / name).exists() for name in selected) or (ui and (dest / "browser").exists()):
        ap.error("Choose a fresh --reports location")
    check_history()
    print("Reports", root, flush=True)
    with isolated():
        for name in selected:
            if name == "fleet":
                fleet(dest)
            elif name == "live":
                live(root / name)
            elif name == "field":
                station(root)
            else:
                suite(name, root)
            verify_cases(root, name)
        if ui:
            browser(dest)


if __name__ == "__main__":
    main()

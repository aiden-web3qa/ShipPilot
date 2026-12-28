"""Check the ST-03 original-media workflow and all 1,877 historical tests by name."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree as ET

from tools.verify_field import HISTORY, named, station
from tools.verify_readiness import environment, suite

BASE = Path("docs/evidence-field/tests")
PREVIOUS = (*HISTORY, "field")


def verify_cases(root, name):
    path = root / name / (name + ".xml")
    expected = (
        sorted(json.loads(Path("tests/fixtures/acceptance-live.json").read_bytes()))
        if name == "live"
        else named(BASE / (name + ".xml"))
    )
    cases = named(path)
    if (
        not cases
        or cases != expected
        or len(set(cases)) != len(cases)
        or any(e.tag in {"failure", "error", "skipped"} for e in ET.parse(path).iter())
    ):
        raise RuntimeError("Missing, duplicated or unsuccessful tests in " + name)
    print("PASS inventory", name, len(cases), flush=True)


def check_day(dest):
    data = json.loads((dest / "device-day.json").read_bytes())
    if not (
        data["virtual_clock"]
        and data["simulated"]
        and not data["physical_usb"]
        and data["seconds"] == data["polls"] == sum(data["states"].values()) == 86400
        and data["max_retry_ms"] == 8000
        and data["final"]["ready"]
        and data["final"]["rebinds"] == 2
        and sum(e["state"] == "OFFLINE" for e in data["events"]) == 34
    ):
        raise RuntimeError("Incomplete simulated device day")


def live(dest):
    dest.mkdir(parents=True, exist_ok=True)
    files = sorted(f.as_posix() for f in Path("tests").glob("live_*.py"))
    if not files:
        raise RuntimeError("Missing station service tests")
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--tb=short",
            *files,
            "--junitxml=" + str(dest / "live.xml"),
        ],
        check=True,
        env={**environment(), "LIVE_REPORT": str(dest)},
    )
    check_day(dest)


def validate_ui(data):
    names = json.loads(Path("tests/fixtures/live-browser.json").read_bytes())
    layouts = data["layouts"]
    if not (
        data["group"] == "live"
        and data["passed"] is True
        and data["simulated"] is True
        and not data["http"]
        and not data["errors"]
        and sorted(data["notes"]) == sorted(names)
        and len(names) == len(set(names)) == 40
        and len(layouts) == 8
        and {(r["p"], r["width"]) for r in layouts}
        == {(p, w) for p in ("summary", "proof") for w in (1360, 768, 360, 320)}
        and all(0 <= r["overflow"] <= 1 for r in layouts)
    ):
        raise RuntimeError("Incomplete browser checks")
    print("PASS live browser", len(names), "layouts", len(layouts), flush=True)


def browser(dest, seconds):
    dest.mkdir(parents=True, exist_ok=True)
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm") or "npm"
    env = {**environment(), "LIVE_REPORT": str(dest)}
    if not env.get("NODE_PATH") and Path(".local/node_modules").is_dir():
        env["NODE_PATH"] = str(Path(".local/node_modules").resolve())
    subprocess.run([npm, "run", "build"], check=True, env=env)
    run = dest / "run"
    cli = [sys.executable, "-m", "pilot.live"]
    subprocess.run([*cli, "demo", "--home", str(run), "--seconds", str(seconds)], env=env, check=True)
    raw = (run / "summary.json").read_bytes()
    report = json.loads(raw)["report"]
    if not (
        report["elapsed_ms"] >= seconds * 1000
        and report["attempts"] == 4
        and report["verified"] == report["blocked"] == 2
        and report["recoveries"] >= 4
        and report["interrupted"] == 0
        and not report["hold"]
        and report["serial_simulated"]
        and report["camera_simulated"]
        and not report["production_open"]
        and not report["field_signed"]
    ):
        raise RuntimeError("Incomplete station rehearsal")
    subprocess.run(
        [*cli, "verify", "--home", str(run), "--sha256", hashlib.sha256(raw).hexdigest()],
        env=env,
        check=True,
    )
    subprocess.run([sys.executable, "-m", "pilot", "--live-test"], check=True, env=env)
    validate_ui(json.loads((dest / "browser/result.json").read_bytes()))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reports", type=Path)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--suite", choices=(*PREVIOUS, "live"))
    mode.add_argument("--browser-only", action="store_true")
    ap.add_argument("--ui", action="store_true")
    ap.add_argument("--seconds", type=int, default=0, help="Minimum service lifetime during UI simulation")
    args = ap.parse_args()
    root = (args.reports or Path("artifacts") / datetime.now().strftime("live-%Y%m%d-%H%M%S")).resolve()
    dest = root / "live"
    selected = [] if args.browser_only else [args.suite] if args.suite else [*PREVIOUS, "live"]
    ui = args.ui or args.browser_only
    if not 0 <= args.seconds <= 86400 or (args.seconds and not ui):
        ap.error("--seconds requires browser checks and a duration of 0 to 86400 seconds")
    if any((root / n).exists() for n in selected) or (
        ui and any((dest / d).exists() for d in ("run", "browser"))
    ):
        ap.error("Choose a fresh --reports location")
    if not args.suite and not args.browser_only:
        previous = [key for n in PREVIOUS for key in named(BASE / (n + ".xml"))]
        if len(previous) != len(set(previous)) or len(previous) != 1877:
            raise RuntimeError("Prior test list changed")
    print("Reports", root, flush=True)
    for name in selected:
        if name == "live":
            live(dest)
        elif name == "field":
            station(root)
        else:
            suite(name, root)
        verify_cases(root, name)
    if ui:
        browser(dest, args.seconds)


if __name__ == "__main__":
    main()

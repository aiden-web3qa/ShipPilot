"""Verify the named 1,692 earlier cases, the station driver suite and local browser checks."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree as ET

from tools.verify_readiness import SUITES, environment, inventory, suite

HISTORY = (*SUITES, "readiness")
PRIOR = Path("docs/evidence-readiness/tests")


def named(path):
    return sorted(k.replace(".", "/") + ".py::" + n for (k, n) in inventory(path).elements())


def verify_cases(root, name):
    xml = root / name / (name + ".xml")
    keys = named(xml)
    expected = (
        json.loads(Path("tests/fixtures/acceptance-field.json").read_bytes())
        if name == "field"
        else named(PRIOR / (name + ".xml"))
    )
    if (
        not keys
        or keys != sorted(expected)
        or len(set(keys)) != len(keys)
        or any(e.tag in {"failure", "error", "skipped"} for e in ET.parse(xml).iter())
    ):
        raise RuntimeError("Unexpected cases: " + name)
    return len(keys)


def station(root):
    dest = root / "field"
    dest.mkdir(parents=True, exist_ok=True)
    files = sorted(str(p) for p in Path("tests").glob("field_*.py"))
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--tb=short",
            *files,
            "--junitxml=" + str(dest / "field.xml"),
        ],
        check=True,
        env=environment(),
    )
    print("PASS field", verify_cases(root, "field"), flush=True)


def validate_ui(data):
    names = json.loads(Path("tests/fixtures/field-browser.json").read_bytes())
    layouts = data["layouts"]
    if not (
        data["passed"] is True
        and data["simulated"] is True
        and not data["http"]
        and not data["errors"]
        and sorted(data["notes"]) == sorted(names)
        and len(set(names)) == len(names)
        and len(layouts) == 8
        and {(row["p"], row["width"]) for row in layouts}
        == {(p, w) for p in ("ok", "failed") for w in (1360, 768, 360, 320)}
        and all(0 <= row["overflow"] <= 1 for row in layouts)
    ):
        raise RuntimeError("Station browser evidence incomplete")
    print("PASS station browser", len(names), "layouts", len(layouts), flush=True)


def browser(root):
    dest = root / "field"
    dest.mkdir(exist_ok=True, parents=True)
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm") or "npm"
    subprocess.run([npm, "run", "build"], check=True)
    env = environment()
    env["FIELD_REPORT"] = str(dest)
    if not env.get("NODE_PATH") and Path(".local/node_modules").is_dir():
        env["NODE_PATH"] = str(Path(".local/node_modules").resolve())
    for key, params, code in (
        ("ok", [], 0),
        ("failed", ["--visual", "FRAME_GAP"], 1),
        ("drift", ["--fault", "SCALE_DRIFT"], 1),
    ):
        result = subprocess.run(
            [sys.executable, "-m", "pilot.field_station", "--output", str(dest / key), *params], env=env
        )
        if result.returncode != code:
            raise RuntimeError("Unexpected trial outcome: " + key)
        doc = json.loads((dest / key / "report.json").read_bytes())["report"]
        if (
            (key == "ok" and not doc["passed"])
            or (key == "failed" and not any("缺帧" in s for s in doc["issues"]))
            or (key == "drift" and ("SCALE_DRIFT" not in doc["issues"] or doc["scanned"]))
            or (key != "ok" and doc["lane"] is not None)
        ):
            raise RuntimeError("Unexpected station decision: " + key)
    subprocess.run([sys.executable, "-m", "pilot", "--field-test"], check=True, env=env)
    validate_ui(json.loads((dest / "browser/result.json").read_bytes()))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reports", type=Path)
    ap.add_argument("--suite", choices=(*HISTORY, "field"))
    ap.add_argument("--ui", action="store_true")
    ap.add_argument("--browser-only", action="store_true")
    args = ap.parse_args()
    root = (args.reports or Path("artifacts") / datetime.now().strftime("station-%Y%m%d-%H%M%S")).resolve()
    print("Reports", root, flush=True)
    if (args.ui or args.browser_only) and any(
        (root / "field" / k).exists() for k in ("ok", "failed", "drift")
    ):
        ap.error("Choose a new --reports directory for station trials")
    if not args.browser_only:
        if not args.suite and sum(len(named(PRIOR / (k + ".xml"))) for k in HISTORY) != 1692:
            raise RuntimeError("Earlier regression list changed")
        for name in [args.suite] if args.suite else [*HISTORY, "field"]:
            if name == "field":
                station(root)
            else:
                suite(name, root)
                verify_cases(root, name)
    if args.ui or args.browser_only:
        browser(root)


if __name__ == "__main__":
    main()

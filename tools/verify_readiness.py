"""Replay the named H09 inventory in fresh local databases, then exercise release scenarios."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree as ET

BASE = Path("docs/evidence-fault/tests")
SUITES = (
    "switch",
    "storage",
    "continuity",
    "v30",
    "trial",
    "p3",
    "fault",
    "pilot",
    "identity",
    "p2",
    "shift",
    "rig",
    "extra30",
    "appeal",
    "endurance",
    "workbench",
)


def inventory(path):
    return Counter((t.attrib["classname"], t.attrib["name"]) for t in ET.parse(path).iter("testcase"))


def environment():
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("CELERY_", "P2_REDIS_", "SHIP_BACKUP_DIR", "SHIP_WITNESS_DIR"))
    }


def suite(name, root):
    dest = root / name
    dest.mkdir(parents=True, exist_ok=True)
    env = environment()
    if name == "v30":
        (dest / "workflow").mkdir(exist_ok=True)
        env.update(P1_REPORT_24=str(dest / "workflow"), P1_REPORT_30=str(dest / "phase30"))
    elif name == "extra30":
        env.update(P1_EXTRA_REPORT=str(dest), P1_REPORT_30=str(dest))
    else:
        env[name.upper() + "_REPORT"] = str(dest)
    xml = dest / (name + ".xml")
    if name in SUITES:
        previous = inventory(BASE / (name + ".xml"))
        files = sorted({m.replace(".", "/") + ".py" for m, _ in previous})
    else:
        files = sorted(p.as_posix() for p in Path("tests").glob("readiness_*.py"))
    if not files or not all(p.startswith("tests/") and Path(p).is_file() for p in files):
        raise RuntimeError("Missing test modules for " + name)
    print("START", name, *files, flush=True)
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--tb=short", *files, "--junitxml=" + str(xml)],
        env=env,
        check=True,
    )
    actual = inventory(xml)
    if name == "readiness":
        expected = json.loads(Path("tests/fixtures/acceptance-readiness.json").read_bytes())
        if sorted(n for _, n in actual.elements()) != sorted(expected) or len(expected) != len(
            set(expected)
        ):
            raise RuntimeError("Readiness case inventory mismatch")
    if (
        not actual
        or (name in SUITES and actual != previous)
        or any(t.tag in {"failure", "error", "skipped"} for t in ET.parse(xml).iter())
    ):
        raise RuntimeError("Unexpected test inventory " + name)
    print("PASS", name, sum(actual.values()), flush=True)


def browser(root):
    dest = root / "readiness"
    env = environment()
    env["READINESS_REPORT"] = str(dest)
    if not env.get("NODE_PATH"):
        local = Path(".local/node_modules")
        if local.is_dir():
            env["NODE_PATH"] = str(local.resolve())
    dest.mkdir(parents=True, exist_ok=True)
    subprocess.run([sys.executable, "-m", "pilot", "--readiness-test"], check=True, env=env)
    payload = json.loads((dest / "browser/result.json").read_bytes())
    expected = json.loads(Path("tests/fixtures/readiness-browser.json").read_bytes())
    layouts = payload["layouts"]
    if not (
        payload["passed"] is True
        and payload["simulated"] is True
        and not payload["errors"]
        and not payload["http"]
        and payload["expected"] == [[401, "/identity/me"]]
        and sorted(payload["notes"]) == sorted(expected)
        and len(expected) == len(set(expected))
        and len(layouts) == 8
        and {(row["p"], row["width"]) for row in layouts}
        == {(p, w) for p in ["pending", "accepted"] for w in [1360, 768, 360, 320]}
        and all(0 <= row["overflow"] <= 1 for row in layouts)
    ):
        raise RuntimeError("Incomplete readiness browser exercise")
    print("PASS readiness browser", len(expected), "layouts", len(layouts))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reports", type=Path, default=Path("artifacts/readiness"))
    ap.add_argument("--suite", choices=(*SUITES, "readiness"))
    ap.add_argument("--ui", action="store_true")
    ap.add_argument("--browser-only", action="store_true")
    args = ap.parse_args()
    root = args.reports.resolve()
    if not args.browser_only:
        for name in [args.suite] if args.suite else [*SUITES, "readiness"]:
            suite(name, root)
    if args.ui or args.browser_only:
        npm = shutil.which("npm.cmd" if os.name == "nt" else "npm") or "npm"
        subprocess.run([npm, "run", "build"], check=True)
        browser(root)


if __name__ == "__main__":
    main()

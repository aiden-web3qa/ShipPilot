"""Run release checks in a new directory. Compare all historical tests by full node id."""

import argparse
import json
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree as ET

from tools import verify_dr as dr
from tools.verify_network import _cases

OLD = Path("docs/evidence-dr/tests")
NEW = Path("tests/acceptance-delivery.json")
HISTORY = (*dr.HISTORY, "dr")
FILES = sorted(p.as_posix() for p in Path("tests").glob("delivery_*.py"))


def inventory():
    cases = {group: _cases(OLD / (group + ".xml")) for group in HISTORY}
    names = [item for group in cases.values() for item in group]
    dr.ensure(len(names) == len(set(names)) == 2643 and len(HISTORY) == 22, "Prior names changed")
    current = json.loads(NEW.read_bytes())
    dr.ensure(
        len(current) == len(set(current)) == 159 and not set(current).intersection(names),
        "New names changed",
    )
    cases["delivery"] = sorted(current)
    return cases


def validate(root, selected=None):
    baseline = inventory()
    total = 0
    for name in selected or baseline:
        path = root / name / (name + ".xml")
        actual = _cases(path)
        dr.ensure(actual == baseline[name], "Not the same test cases: " + name)
        if name != "delivery":
            old = next(ET.parse(OLD / path.name).iter("testsuite"))
            latest = next(ET.parse(path).iter("testsuite"))
            dr.ensure(old.attrib["timestamp"] != latest.attrib["timestamp"], "Not rerun: " + name)
        total += len(actual)
        print("PASS", name, len(actual), flush=True)
    print("PASS total", total, flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--reports", type=Path)
    p.add_argument("--suite", choices=(*HISTORY, "delivery"))
    p.add_argument("--ui", action="store_true")
    p.add_argument("--validate-only", action="store_true")
    a = p.parse_args()
    dest = (a.reports or Path("artifacts") / datetime.now().strftime("delivery-%Y%m%d-%H%M%S")).resolve()
    groups = [a.suite] if a.suite else list(inventory())
    if not a.validate_only:
        dr.ensure(all(not (dest / g).exists() for g in groups), "Use a clean reports folder")
        if a.suite != "delivery":
            cmd = [sys.executable, "-B", "-m", "tools.verify_dr", "--reports", str(dest)]
            if a.suite:
                cmd += ["--suite", a.suite]
            if a.ui:
                cmd.append("--ui")
            subprocess.run(cmd, check=True)
        elif a.ui:
            p.error("Use --ui for a full run or the network suite")
        if "delivery" in groups:
            folder = dest / "delivery"
            folder.mkdir(parents=True, exist_ok=False)
            # These tests deliberately refuse business data under the program tree.
            with tempfile.TemporaryDirectory(prefix="wh1-deploy-") as sandbox:
                subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "pytest",
                        "-q",
                        "--tb=short",
                        "-W",
                        "error",
                        *FILES,
                        "--basetemp=" + str(Path(sandbox) / "cases"),
                        "--junitxml=" + str(folder / "delivery.xml"),
                    ],
                    check=True,
                )
    validate(dest, groups)
    if a.ui:
        dr.ui(dest / "network")


if __name__ == "__main__":
    main()

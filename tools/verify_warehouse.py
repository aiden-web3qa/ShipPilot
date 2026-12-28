"""Repeat WH1 delivery regression, warehouse cases and optional browser checks."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree as ET

from tools import verify_delivery as previous
from tools.verify_dr import ensure
from tools.verify_network import _cases, environment
from tools.warehouse_walk import walk


def read(p):
    return json.loads(Path(p).read_bytes())


def verify(dest, ui):
    previous.validate(dest)
    for group, names in previous.inventory().items():
        current = dest / group / (group + ".xml")
        original = Path("docs/evidence-delivery/tests") / current.name
        ensure(names == _cases(original), "Baseline " + group)

        def stamp(path):
            return next(ET.parse(path).iter("testsuite")).attrib["timestamp"]

        ensure(stamp(current) != stamp(original), "Not rerun " + group)
    folder = dest / "warehouse"
    names = _cases(folder / "warehouse.xml")
    ensure(names == read("tests/acceptance-warehouse.json") and len(names) == 48, "Warehouse coverage")
    data = read(folder / "badge.json")
    ensure(
        data["decoded_bytes"]["brief"] * 30 < data["decoded_bytes"]["full"]
        and all(len(data["samples_ms"][x]) == 20 for x in ("brief", "full")),
        "Badge samples",
    )
    samples = read(folder / "probes.json")["checks"]
    ensure(
        len(samples) == 20
        and all("FAIL" not in x.values() and x["hub-runtime"] == "PASS" for x in samples),
        "Diagnostics",
    )
    print("PASS 2802 regression +", len(names), "warehouse = 2850", flush=True)
    if ui:
        previous.dr.ui(dest / "network")
        amount = 0
        for group, items in read("tests/warehouse-browser.json").items():
            result = read(dest / group / "result.json")
            ensure(
                result["simulated"] is result["passed"] is True
                and not result["errors"]
                and not result["http"]
                and sorted(items) == sorted(result["notes"])
                and len(items) == len(set(items)),
                group,
            )
            amount += len(items)
        print("PASS browser", amount, "+ 77 network / service", flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--reports", type=Path)
    p.add_argument("--ui", action="store_true")
    p.add_argument("--validate-only", action="store_true")
    a = p.parse_args()
    dest = (a.reports or Path("artifacts") / datetime.now().strftime("warehouse-%Y%m%d-%H%M%S")).resolve()
    if not a.validate_only:
        ensure(not dest.exists(), "Choose a fresh folder")

        def run(*args):
            subprocess.run([sys.executable, "-B", "-m", *args], check=True, env=environment())

        run("tools.verify_delivery", "--reports", str(dest), *(["--ui"] if a.ui else []))
        folder = dest / "warehouse"
        folder.mkdir()
        files = sorted(p.as_posix() for p in Path("tests").glob("warehouse_*.py"))
        with tempfile.TemporaryDirectory(prefix="wh-run-") as tmp:
            subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "pytest",
                    "-q",
                    "-W",
                    "error",
                    *files,
                    "--basetemp=" + str(Path(tmp) / "cases"),
                    "--junitxml=" + str(folder / "warehouse.xml"),
                ],
                env={**environment(), "WH_REPORT": str(folder)},
                check=True,
            )
        run("tools.warehouse_probe", str(folder / "probes.json"))
        if a.ui:
            os.environ["WORKBENCH_REPORT"] = os.environ["IDENTITY_REPORT"] = str(dest / "legacy")
            for name in ["floor", "cases", "manage", "handoff", "layout"]:
                run("pilot", "--workbench-test", name)
            run("pilot", "--identity-test")
            for name in ["floor", "cases", "control", "login"]:
                walk(name, dest / "walk")
            subprocess.run(["node", "tests/warehouse-manifest.cjs", str(dest / "walk")], check=True)
    verify(dest, a.ui)


if __name__ == "__main__":
    main()

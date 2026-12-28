"""Exercise the WH1 TLS hub, four station processes and 2,218 prior tests by name."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree as ET

from tools import verify_fleet
from tools.verify_field import named, station
from tools.verify_live import live
from tools.verify_readiness import environment, suite

BASE = Path("docs/evidence-fleet/tests")
FIXTURES = Path("tests/fixtures")
HISTORY = (*verify_fleet.HISTORY, "fleet")


@contextmanager
def isolated():
    with verify_fleet.isolated():
        old = os.environ.pop("SHIP_HUB_HOME", None)
        try:
            yield
        finally:
            if old is not None:
                os.environ["SHIP_HUB_HOME"] = old


def _cases(path):
    report = ET.parse(path)
    groups = list(report.iter("testsuite"))
    cases = named(path)
    if (
        not cases
        or len(groups) != 1
        or int(groups[0].attrib["tests"]) != len(cases)
        or len(set(cases)) != len(cases)
        or any(int(groups[0].attrib[k]) for k in ("failures", "errors", "skipped"))
        or any(e.tag in {"failure", "error", "skipped"} for e in report.iter())
    ):
        raise RuntimeError("Incomplete or unsuccessful suite " + path.stem)
    return cases


def check_history():
    if len(HISTORY) != 20 or set(HISTORY) != {p.stem for p in BASE.glob("*.xml")}:
        raise RuntimeError("Prior suite list changed")
    previous = [case for group in HISTORY for case in _cases(BASE / (group + ".xml"))]
    if len(previous) != 2218 or len(set(previous)) != len(previous):
        raise RuntimeError("Prior test inventory changed")
    print("PASS historical inventory", len(previous), flush=True)


def verify_cases(root, name):
    expected = (
        sorted(json.loads((FIXTURES / "acceptance-network.json").read_bytes()))
        if name == "network"
        else named(BASE / (name + ".xml"))
    )
    cases = _cases(root / name / (name + ".xml"))
    if cases != expected:
        raise RuntimeError("Test names changed in " + name)
    print("PASS inventory", name, len(cases), flush=True)


def validate_exchange(data):
    jobs = data["jobs"]
    proofs = data["verified"]
    by_receipt = {j["receipt"]: j for j in jobs}
    if not (
        data["tls"] is data["simulated"] is data["alarm_closed"] is True
        and data["field_signed"] is data["production_open"] is False
        and data["stations"] == ["ST-03", "ST-04", "RC-02", "RC-03"]
        and data["revoked"] == "RC-03"
        and data["offline_buffered"] == 2
        and type(data["central_restart_pending"]) is int
        and data["central_restart_pending"] == 1
        and len(jobs) == len(proofs) == len(by_receipt) == 3
        and len({j["id"] for j in jobs}) == 3
        and all(j["stage"] == "DONE" and re.fullmatch("[0-9a-f]{32}", j["receipt"]) for j in jobs)
        and {p["receipt"] for p in proofs} == set(by_receipt)
        and {p["station"] for p in proofs} == {"ST-03", "RC-02", "ST-04"}
        and all(
            p["simulated"] is p["verified"] is True
            and p["production_open"] is False
            and p["warehouse"] == "WH1"
            and re.fullmatch("[0-9a-f]{64}", p["sha256"])
            and set(p["media"]) == {"top", "side"}
            and all(
                re.fullmatch("[0-9a-f]{64}", m["sha256"]) and 0 < m["bytes"] <= 262144
                for m in p["media"].values()
            )
            and p["station"] == by_receipt[p["receipt"]]["station"]
            and p["parcel"] == by_receipt[p["receipt"]]["parcel"]
            for p in proofs
        )
    ):
        raise RuntimeError("Incomplete hub and station exchange")
    print("PASS TLS hub, four processes and three verified receipts", flush=True)


def network(dest):
    files = sorted(p.as_posix() for p in Path("tests").glob("net_*.py"))
    if "tests/net_flow.py" not in files:
        raise RuntimeError("Missing network integration tests")
    dest.mkdir(parents=True, exist_ok=False)
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--tb=short",
            *files,
            "--junitxml=" + str(dest / "network.xml"),
        ],
        check=True,
        env={**environment(), "NETWORK_REPORT": str(dest)},
    )
    from hashlib import sha256

    data = json.loads((dest / "exchange.json").read_bytes())
    validate_exchange(data)
    for row in data["verified"]:
        for view, doc in row["media"].items():
            clip = (dest / row["station"] / (view + ".mp4")).read_bytes()
            if sha256(clip).hexdigest() != doc["sha256"] or len(clip) != doc["bytes"]:
                raise RuntimeError("Missing or changed station sample")


def validate_ui(data):
    expected = json.loads((FIXTURES / "net-browser.json").read_bytes())
    layouts = data["layouts"]
    if not (
        data["group"] == "network"
        and data["passed"] is data["simulated"] is True
        and data["errors"] == data["http"] == []
        and data["expected"] == [[409, "/network/actions"]]
        and sorted(data["notes"]) == sorted(expected)
        and len(expected) == len(set(expected)) == 58
        and len(layouts) == 8
        and {(r["p"], r["width"]) for r in layouts}
        == {(page, width) for page in ("board", "alerts") for width in (1360, 768, 360, 320)}
        and all(type(r["overflow"]) in (int, float) and 0 <= r["overflow"] <= 1 for r in layouts)
    ):
        raise RuntimeError("Incomplete network browser exercise")
    print("PASS network browser", len(expected), "layouts", len(layouts), flush=True)


def browser(dest):
    dest.mkdir(parents=True, exist_ok=True)
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm") or "npm"
    env = {**environment(), "NETWORK_REPORT": str(dest)}
    if not env.get("NODE_PATH") and Path(".local/node_modules").is_dir():
        env["NODE_PATH"] = str(Path(".local/node_modules").resolve())
    subprocess.run([npm, "run", "build"], check=True, env=env)
    subprocess.run([sys.executable, "-m", "pilot", "--network-test"], check=True, env=env)
    validate_ui(json.loads((dest / "browser/result.json").read_bytes()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--suite", choices=(*HISTORY, "network"))
    mode.add_argument("--browser-only", action="store_true")
    parser.add_argument("--ui", action="store_true", help="Also run the supervisor network UI checks")
    args = parser.parse_args()
    root = (args.reports or Path("artifacts") / datetime.now().strftime("network-%Y%m%d-%H%M%S")).resolve()
    dest = root / "network"
    selected = [] if args.browser_only else [args.suite] if args.suite else [*HISTORY, "network"]
    ui = args.ui or args.browser_only
    if any((root / name).exists() for name in selected) or (ui and (dest / "browser").exists()):
        parser.error("Choose a fresh --reports location")
    check_history()
    print("Reports", root, flush=True)
    with isolated():
        for name in selected:
            if name == "network":
                network(dest)
            elif name == "fleet":
                verify_fleet.fleet(root / name)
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

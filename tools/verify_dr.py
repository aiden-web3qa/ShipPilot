"""WH1 service and recovery acceptance, including the exact 2,431 previous cases."""

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from tools import verify_network as net

BASE = Path("docs/evidence-network/tests")
FIXTURES = Path("tests/fixtures")
HISTORY = (*net.HISTORY, "network")
FILES = sorted(p.as_posix() for p in Path("tests").glob("dr_*.py"))


def ensure(value, msg):
    if not value:
        raise RuntimeError(msg)


def load(path):
    return json.loads(path.read_bytes())


def history():
    ensure(set(HISTORY) == {p.stem for p in BASE.glob("*.xml")}, "Prior suite mismatch")
    items = [k for name in HISTORY for k in net._cases(BASE / (name + ".xml"))]
    ensure(len(items) == len(set(items)) == 2431, "Missing or repeated prior cases")
    print("PASS prior cases", len(items), flush=True)


def verify(root, name):
    items = net._cases(root / name / (name + ".xml"))
    expected = load(FIXTURES / "acceptance-dr.json") if name == "dr" else net._cases(BASE / (name + ".xml"))
    ensure(items == sorted(expected), "Run scope changed for " + name)
    print("PASS", name, len(items), flush=True)


def flow(dest):
    handover = load(dest / "recovery.json")
    clock = load(dest / "calendar.json")
    for item in (handover, clock):
        ensure(
            item["simulated"] is True and item["field_signed"] is item["production_open"] is False, "Scope"
        )
    ensure(
        handover["snapshot"] <= handover["interruption"] <= handover["resumed"]
        and handover["interruption"] - handover["snapshot"] == handover["window_s"]
        and handover["elapsed_s"] > 0
        and handover["field_target_approved"] is False
        and len(set(handover["receipts"])) == len(handover["receipts"]) == 2
        and all(
            handover[k] is True
            for k in ("reconciled", "primary_offline", "old_token_refused", "new_supervisor_session")
        ),
        "Incomplete recovery",
    )
    ensure(
        clock["clock"] == "injected"
        and clock["days"] == 7
        and clock["snapshots"] == 672
        and clock["cumulative"] == list(range(96, 673, 96))
        and clock["recovered"] == clock["failures_injected"] == 7
        and clock["retained"] == 3,
        "Incomplete calendar",
    )
    print("PASS isolated recovery and 672 scheduled backups", flush=True)


def ui(dest):
    net.validate_ui(load(dest / "browser/result.json"))
    service = load(dest / "browser/managed.json")
    notes = service["notes"]
    ensure(
        service["simulated"] is True
        and len(notes) == len(set(notes)) == 19
        and sorted(notes) == sorted(load(FIXTURES / "dr-browser.json")),
        "Service checks",
    )
    widths = service["widths"]
    ensure(
        len(widths) == 8
        and {(r["state"], r["width"]) for r in widths}
        == {(s, w) for s in ("RUNNING", "DEGRADED") for w in (1360, 768, 360, 320)}
        and all(0 <= r["overflow"] <= 1 for r in widths),
        "Layout",
    )
    print("PASS supervisor service status checks", len(notes), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports", type=Path)
    parser.add_argument("--suite", choices=(*HISTORY, "dr"))
    parser.add_argument("--ui", action="store_true")
    args = parser.parse_args()
    root = (args.reports or Path("artifacts") / datetime.now().strftime("dr-%Y%m%d-%H%M%S")).resolve()
    groups = [args.suite] if args.suite else [*HISTORY, "dr"]
    history()
    if any((root / name).exists() for name in groups) or (args.ui and (root / "network/browser").exists()):
        parser.error("Use a fresh reports directory")
    with net.isolated():
        for name in groups:
            if name == "dr":
                dest = root / "dr"
                dest.mkdir(parents=True, exist_ok=False)
                subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "pytest",
                        "-q",
                        "--tb=short",
                        *FILES,
                        "--junitxml=" + str(dest / "dr.xml"),
                    ],
                    check=True,
                    env={**net.environment(), "DR_REPORT": str(dest)},
                )
                flow(dest)
            elif name == "network":
                net.network(root / name)
            elif name == "fleet":
                net.verify_fleet.fleet(root / name)
            elif name == "live":
                net.live(root / name)
            elif name == "field":
                net.station(root)
            else:
                net.suite(name, root)
            verify(root, name)
        if args.ui:
            os.environ["DR_BROWSER"] = "1"
            net.browser(root / "network")
            ui(root / "network")


if __name__ == "__main__":
    main()

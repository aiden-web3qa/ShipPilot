"""Re-run the fault lab. Separate fresh run evidence from packaged sample data."""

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
    parser = argparse.ArgumentParser()
    parser.add_argument("--reports", type=Path, default=Path("artifacts"))
    parser.add_argument("--ui", action="store_true")
    parser.add_argument("--fault-only", action="store_true")
    args = parser.parse_args()
    root = args.reports.resolve()
    dest = root / "fault"
    dest.mkdir(parents=True, exist_ok=True)
    os.environ["FAULT_REPORT"] = str(dest)
    os.environ["PYTHONUTF8"] = "1"
    for name in list(os.environ):
        if name.startswith(("CELERY_", "P2_REDIS_")):
            os.environ.pop(name)
    if args.ui and not os.environ.get("NODE_PATH"):
        for folder in (Path(".local/node_modules"), Path(sys.base_prefix).parent / "node/node_modules"):
            if (folder / "playwright/package.json").exists():
                os.environ["NODE_PATH"] = str(folder.resolve())
                break
    py = sys.executable

    def run(*cmd):
        print(">", *cmd, flush=True)
        subprocess.run(cmd, check=True)

    files = sorted(str(p) for p in Path("tests").glob("fault_*.py"))
    if not files:
        raise RuntimeError("Missing fault tests")
    src = [
        "pilot",
        "tools",
        "lab",
        "edge",
        "ops/watch.py",
        "phase2",
        "phase3",
        *files,
    ]
    run(py, "-m", "ruff", "format", "--check", *src)
    run(py, "-m", "ruff", "check", *src)
    run(py, "-m", "mypy", *src)
    if not args.fault_only:
        run(py, "-m", "tools.verify_trial", "--reports", str(root), *(["--ui"] if args.ui else []))
        verify_fallback(root)
    else:
        run(py, "-m", "pip", "check")
        run(shutil.which("npm.cmd" if os.name == "nt" else "npm") or "npm", "run", "build")
    xml = dest / "fault.xml"
    run(py, "-m", "pytest", "-q", "--tb=short", *files, "--junitxml=" + str(xml))
    inventory = Path("tests/fixtures/acceptance-fault.json")
    check_inventory(xml, inventory)
    names = [e.attrib["name"] for e in ElementTree.parse(xml).iter("testcase")]
    if len(names) != len(set(names)) or sorted(names) != sorted(json.loads(inventory.read_text("utf8"))):
        raise RuntimeError("Unexpected fault case inventory")

    verified = verify_reports(dest)
    print("PASS fault signed flow", len(verified))
    run(py, "-m", "pilot", "--smoke")

    if args.ui:
        run(py, "-m", "pilot", "--fault-test")
        print("PASS fault browser checks", verify_browser(dest))
    print("PASS fault", len(names), "with browser" if args.ui else "without browser")


def verify_fallback(root):
    """Check the earlier independent T18-02 runs, not a historic archived verdict."""
    p2 = json.loads((root / "p2/fallback.json").read_bytes())
    p3 = json.loads((root / "p3/runtime.json").read_bytes())
    failed = p3["T18-02"]
    clean = p3["T18-02-clean"]
    after = clean["after_stop"]
    if not (
        p2["graph"] == 503
        and p2["task"] == "MANUAL"
        and p2["deadline"] is None
        and p2["first_phase_review"] == 2
        and p2["zip_read"] is True
        and failed["graph"] == 503
        and failed["received"] is True
        and failed["retained_manual"] is True
        and failed["queue"] == "PAUSED"
        and failed["model"] == "MANUAL"
        and failed["shadow_errors_injected"] >= 1
        and failed["stamp_before"] == "TSA_PENDING"
        and failed["stamp_after"] == "VERIFIED_SIMULATION"
        and failed["stamp_attempts"] == 2
        and failed["first_phase_review"] == "NEED_INFO"
        and failed["review_writes"] == failed["review_events"] == 1
        and failed["zip_reverified"] is True
        and failed["retry_errors"] == [0, 0]
        and clean["stamp"] == "VERIFIED_SIMULATION"
        and clean["pair"] is True
        and clean["workers_stopped"] is True
        and clean["shadow_errors"] == clean["stamp_errors"] == clean["assist_errors"] == 0
        and after["mode"] == "RULE"
        and after["prediction"] == {"fallback": "DISABLED"}
        and after["review"] == "NEED_INFO"
        and after["ocr"] == after["compare"] == "READY"
        and after["graph"] is True
    ):
        raise RuntimeError("Incomplete T18-02 fallback, single review or recovery evidence")
    print("PASS T18-02 phase 2 and phase 3 fallback and recovery")


def _recovered(packet, pin):
    from pilot.verify_report import verify

    signature = verify(packet, pin)
    doc = packet["report"]
    if not (
        doc["format"] == "fault/1"
        and doc["simulated"] is True
        and doc["production_open"] is False
        and doc["field_signed"] is False
        and doc["isolated"] == []
        and {"isolate", "probe", "recover"} <= {row["action"] for row in doc["events"]}
        and doc["revision"] == doc["events"][-1]["revision"]
    ):
        raise RuntimeError("Expected a recovered, simulated fault rehearsal")
    return {"fingerprint": pin, "sha256": signature}


def verify_stamp(dest):
    stamp = json.loads((dest / "flow/stamp.json").read_bytes())
    if not (
        stamp["simulated"] is True
        and stamp["third_party"] is False
        and stamp["pending"] == "TSA_PENDING"
        and stamp["restored"] == "VERIFIED_SIMULATION"
        and type(stamp["attempts"]) is int
        and stamp["attempts"] == 2
        and stamp["same_request"] is True
        and stamp["automatic_retry"] is False
    ):
        raise RuntimeError(
            "Expected an explicit second attempt on the original simulated timestamp request"
        )
    return stamp


def verify_reports(dest):
    verify_stamp(dest)
    print("PASS fault simulated stamp, same request and explicit retry")
    pin = json.loads((dest / "flow/pin.json").read_bytes())["fingerprint"]
    packet = json.loads((dest / "flow/recovered.json").read_bytes())
    manual = json.loads((dest / "flow/manual.json").read_bytes())
    if not (
        manual["simulated"] is True
        and manual["verified"] is True
        and len(bytes.fromhex(manual["old_package_sha256"])) == 32
        and manual["superseded_grant"] == 409
        and manual["version_before"] >= 3
        and manual["version_after"] == manual["version_before"] + 1
        and manual["review_writes"] == manual["review_events"] == 1
        and manual["manual"] == "MANUAL"
        and manual["result"] == "NEED_INFO"
        and packet["report"]["events"][-1]["action"] == "recover"
        and set(packet["report"]["events"][-1]["components"]) == {"queue", "model", "graph", "stamp"}
    ):
        raise RuntimeError("Missing manual review, prior export or recovery evidence")
    return {"flow/recovered.json": _recovered(packet, pin)}


def verify_browser_result(data, packet):
    expected = json.loads(Path("tests/fixtures/fault-browser.json").read_bytes())
    names = data["notes"]
    if not (
        data["group"] == "fault"
        and data["passed"] is True
        and data["simulated"] is True
        and data["http"] == []
        and data["errors"] == []
        and names
        and len(names) == len(set(names))
        and sorted(names) == sorted(expected)
        and data["expected"] == [[409, "/fault/actions"]]
    ):
        raise RuntimeError("Incomplete fault browser checks")
    states = ("overview", "isolate", "review", "restored")
    widths = (320, 360, 768, 1024, 1360)
    layouts = data["layouts"]
    if not (
        len(layouts) == len(states) * len(widths)
        and all(0 <= row["overflow"] <= 1 for row in layouts)
        and {(r["p"], r["width"]) for r in layouts} == {(p, w) for p in states for w in widths}
    ):
        raise RuntimeError("Incomplete fault layouts")
    return _recovered(packet, data["fingerprint"])


def verify_browser(dest):
    d = dest / "browser/fault"
    data = json.loads((d / "result.json").read_bytes())
    verify_browser_result(data, json.loads((d / "export.json").read_bytes()))
    return len(data["notes"])


if __name__ == "__main__":
    main()

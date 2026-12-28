"""Re-run the switch lab. Separate fresh run evidence from packaged sample data."""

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
    parser.add_argument("--switch-only", action="store_true")
    args = parser.parse_args()
    root = args.reports.resolve()
    dest = root / "switch"
    dest.mkdir(parents=True, exist_ok=True)
    os.environ["SWITCH_REPORT"] = str(dest)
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

    files = sorted(str(p) for p in Path("tests").glob("switch_*.py"))
    src = [
        "pilot",
        "tools",
        "lab",
        "edge",
        "ops/watch.py",
        "phase2/api.py",
        "phase2/runtime.py",
        "phase3/runtime.py",
        *files,
    ]
    run(py, "-m", "ruff", "format", "--check", *src)
    run(py, "-m", "ruff", "check", *src)
    run(py, "-m", "mypy", *src)
    if not args.switch_only:
        run(py, "-m", "tools.verify_continuity", "--reports", str(root), *(["--ui"] if args.ui else []))
    else:
        run(py, "-m", "pip", "check")
        run(shutil.which("npm.cmd" if os.name == "nt" else "npm") or "npm", "run", "build")
    xml = dest / "switch.xml"
    run(py, "-m", "pytest", "-q", "--tb=short", *files, "--junitxml=" + str(xml))
    inventory = Path("tests/fixtures/acceptance-switch.json")
    check_inventory(xml, inventory)
    names = [e.attrib["name"] for e in ElementTree.parse(xml).iter("testcase")]
    if sorted(names) != sorted(json.loads(inventory.read_text("utf8"))):
        raise RuntimeError("Unexpected switch case inventory")

    verify_reports(dest)
    run(py, "-m", "pilot", "--smoke")

    if args.ui:
        run(py, "-m", "pilot", "--switch-test")
        print("PASS switch browser checks", verify_browser(dest))
    print("PASS switch", len(names), "with browser" if args.ui else "without browser")


def verify_reports(dest):
    from pilot.verify_report import verify

    folder = dest / "flow"
    signed = {}
    for name in ("upgrade", "rollback", "fault", "watchdog", "interrupted"):
        pinfile = "pin" if name in ("upgrade", "rollback") else name + "-pin"
        pin = json.loads((folder / (pinfile + ".json")).read_bytes())["fingerprint"]
        path = folder / (name + ".json")
        packet = json.loads(path.read_bytes())
        signed[path.relative_to(dest).as_posix()] = dict(fingerprint=pin, sha256=verify(packet, pin))
        doc = packet["report"]
        if not (
            doc["before_digest"] == doc["after_digest"]
            and not doc["differences"]
            and doc["status"] == ("APPLIED" if name in ("upgrade", "rollback") else "ROLLED_BACK")
        ):
            raise RuntimeError("Inconsistent rollout " + name)
        if not {
            "upgrade": doc["counts"]["pending"] == 1,
            "rollback": doc["counts"]["receipts"] == 2 and doc["kind"] == "rollback",
            "fault": doc["error"] == "PROBE_FAILED" and doc["counts"]["pending"] == 1,
            "watchdog": doc["trigger"] == "watchdog" and doc["counts"]["orders"] == 1,
            "interrupted": doc["error"] == "SWITCH_INTERRUPTED",
        }[name]:
            raise RuntimeError("Wrong scenario " + name)
    return signed


def verify_browser(dest):
    from pilot.verify_report import verify

    d = dest / "browser/switch"
    data = json.loads((d / "result.json").read_bytes())
    names = data["notes"]
    expected = json.loads(Path("tests/fixtures/switch-browser.json").read_text("utf8"))
    if not (
        data["group"] == "switch"
        and data["passed"]
        and data["simulated"]
        and not data["http"]
        and not data["errors"]
        and sorted(names) == sorted(expected)
        and sorted(data["expected"]) == sorted([[409, "/v1/orders/events"], [409, "/switch/actions"]])
        and len(names) == len(set(names))
    ):
        raise RuntimeError("Incomplete switch checks")
    layouts = data["layouts"]
    if (
        len(layouts) != 15
        or any(r["overflow"] > 1 for r in layouts)
        or {(x["p"], x["width"]) for x in layouts}
        != {(p, w) for p in ("selection", "review", "fallback") for w in (320, 360, 768, 1024, 1360)}
    ):
        raise RuntimeError("Incomplete switch layouts")
    packet = json.loads((d / "export.json").read_bytes())
    verify(packet, data["fingerprint"])
    if packet["report"]["status"] != "ROLLED_BACK" or packet["report"]["error"] != "PROBE_FAILED":
        raise RuntimeError("Missing fallback")
    return len(names)


if __name__ == "__main__":
    main()

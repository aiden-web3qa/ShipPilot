"""Re-run the appeal lab. Separate fresh run evidence from packaged sample data."""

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
    parser.add_argument("--appeal-only", action="store_true")
    args = parser.parse_args()
    root = args.reports.resolve()
    dest = root / "appeal"
    dest.mkdir(parents=True, exist_ok=True)
    os.environ["APPEAL_REPORT"] = str(dest)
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

    files = sorted(str(p) for p in Path("tests").glob("appeal_*.py"))
    src = ["pilot", "tools", "edge", "ops/watch.py", *files]
    run(py, "-m", "ruff", "format", "--check", *src)
    run(py, "-m", "ruff", "check", *src)
    run(py, "-m", "mypy", *src)
    if not args.appeal_only:
        run(py, "-m", "tools.verify_endurance", "--reports", str(root), *(["--ui"] if args.ui else []))
    else:
        run(py, "-m", "pip", "check")
        run(shutil.which("npm.cmd" if os.name == "nt" else "npm") or "npm", "run", "build")
    xml = dest / "appeal.xml"
    run(py, "-m", "pytest", "-q", "--tb=short", *files, "--junitxml=" + str(xml))
    inventory = Path("tests/fixtures/acceptance-appeal.json")
    check_inventory(xml, inventory)
    names = [e.attrib["name"] for e in ElementTree.parse(xml).iter("testcase")]
    if sorted(names) != sorted(json.loads(inventory.read_text("utf8"))):
        raise RuntimeError("Unexpected appeal case inventory")

    run(py, "-m", "pilot", "--smoke")
    if args.ui:
        run(py, "-m", "pilot", "--appeal-test")
    verify_evidence(dest, args.ui)
    print("PASS appeal", len(names), "with browser" if args.ui else "without browser")


def verify_evidence(dest, ui):
    from pilot import appeal_pack as pack
    from pilot.verify_report import verify

    def load(name):
        return json.loads((dest / name).read_bytes())

    reports = ["flow/" + n + ".json" for n in ("case", "dual", "reassigned", "report", "simulated-readers")]
    pins = {}
    if ui:
        browser = load("browser/result.json")
        if (
            not browser["passed"]
            or not browser["notes"]
            or browser["errors"]
            or not all(row["ok"] for row in browser["notes"])
            or not all(row["overflow"] <= 1 for row in browser["layouts"])
        ):
            raise RuntimeError("Browser appeal checks incomplete")
        reports.append("browser/export.json")
    for name in reports:
        packet = load(name)
        pin = browser["fingerprint"] if name.startswith("browser/") else packet["fingerprint"]
        pins[name] = dict(fingerprint=pin, sha256=verify(packet, pin))
    for group, base, ack, envelope in [
        ("flow", "dual.zip", "dual-receipt.json", "dual.json"),
        ("flow", "initial.zip", "initial.json", "report.json"),
        *([("browser", "submission.zip", "receipt.json", "export.json")] if ui else []),
    ]:
        here = Path(group)
        doc = load(here / envelope)["report"]
        meta = pack.verify((dest / here / base).read_bytes(), doc["sender"])
        pack.verify_receipt(load(here / ack), meta, doc["receiver"])
    for mode in ("SIM", "IMAGES"):
        for case in ("full", "refund"):
            folder = Path("pack") / mode / case
            check = load(folder / "checks.json")
            meta = pack.verify((dest / folder / "submission.zip").read_bytes(), check["archive_pin"])
            if meta != check["meta"]:
                raise RuntimeError("Changed delivery")
            pack.verify_receipt(load(folder / "receipt.json"), meta, check["receiver_pin"])
            if mode == "IMAGES":
                pack.verify_images(dest / folder / "images", meta)
    print("PASS signed appeal reports", len(reports), "and individual delivery items")
    return pins


if __name__ == "__main__":
    main()

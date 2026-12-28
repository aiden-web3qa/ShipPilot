"""Offline check of release inputs, ST-03 service records and the full previous case inventory."""

import csv
import hashlib
import json
import math
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[3]
DOCS = ROOT / "docs"
BASE = DOCS / "evidence-field"
HERE = DOCS / "evidence-live"
FIXTURES = ROOT / "tests/fixtures"
REGRESSION = 1877
HEADER = ["阶段", "测试源码", "用例名称", "结果", "耗时（秒）", "批次开始时间", "证据路径"]


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def unique(pairs):
    result = dict(pairs)
    check(len(result) == len(pairs), "Duplicate JSON field")
    return result


def load(path):
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def names(file):
    items = load(FIXTURES / file)
    check(isinstance(items, list) and items and all(isinstance(k, str) and k for k in items), file)
    check(len(set(items)) == len(items), "Duplicate case in " + file)
    return sorted(items)


def hashes(name, base):
    index = load(HERE / (name + ".json"))
    check(isinstance(index, dict) and index, "Missing " + name)
    for key, value in index.items():
        path = (base / key).resolve()
        check(
            path.is_relative_to(base)
            and path.relative_to(base).as_posix() == key
            and path.is_file()
            and hashlib.sha256(path.read_bytes()).hexdigest() == value,
            "File or SHA-256 mismatch: " + key,
        )
    print("PASS", name, len(index))
    return set(index)


def read_csv(file):
    with (DOCS / file).open(encoding="utf-8-sig", newline="") as fp:
        reader = csv.reader(fp)
        check(next(reader) == HEADER, "CSV columns: " + file)
        rows = [tuple(row) for row in reader]
    check(all(len(row) == len(HEADER) and row[0] and row[3] == "通过" for row in rows), file)
    return rows


def junit(path):
    root = ElementTree.parse(path).getroot()
    suites = list(root.iter("testsuite"))
    check(len(suites) == 1, "Expected one suite in " + path.name)
    suite = suites[0]
    cases = list(suite.iter("testcase"))
    check(
        cases
        and len(cases) == len(list(root.iter("testcase"))) == int(suite.attrib["tests"])
        and all(int(suite.attrib[k]) == 0 for k in ("failures", "errors", "skipped"))
        and not any(node.tag in ("failure", "error", "skipped") for node in root.iter()),
        "Missing or unsuccessful cases: " + path.name,
    )
    keys = [(case.attrib["classname"], case.attrib["name"]) for case in cases]
    check(len(set(keys)) == len(keys), "Duplicate case: " + path.name)
    return suite.attrib["timestamp"], cases, sorted(keys)


def inventories(summary, inputs):
    previous = read_csv("单工位硬件接入与试运行验收明细.csv")
    current = read_csv("原片入链与工位常驻服务验收明细.csv")
    added = names("acceptance-live.json")
    total = REGRESSION + len(added)
    check(len(previous) == REGRESSION and len(current) == total, "CSV totals")
    check(
        Counter(row[:3] for row in previous) == Counter(row[:3] for row in current[:REGRESSION]),
        "Previous CSV scope changed",
    )
    baseline = {path.stem: path for path in (BASE / "tests").glob("*.xml")}
    labels = {Path(row[6]).stem: row[0] for row in previous}
    check(len(baseline) == 18 and set(labels) == set(baseline), "Previous suite list")
    labels["live"] = current[REGRESSION][0]
    files = {path.stem: path for path in (HERE / "tests").glob("*.xml")}
    check(set(files) == set(labels) and len(files) == 19, "Delivered suite list")
    expected = []
    counts = {}
    for name, path in files.items():
        stamp, cases, keys = junit(path)
        if name in baseline:
            check(junit(baseline[name])[2] == keys, "Previous case mismatch: " + name)
        else:
            check(sorted(k.replace(".", "/") + ".py::" + n for k, n in keys) == added, "New case inventory")
            check(all(module.startswith("tests.live_") for module, _ in keys), "New test modules")
        counts[name] = len(cases)
        for case in cases:
            data = case.attrib
            module = data["classname"].replace(".", "/") + ".py"
            elapsed = float(data["time"])
            check(module in inputs and math.isfinite(elapsed) and elapsed >= 0, module)
            expected.append(
                (
                    labels[name],
                    module,
                    data["name"],
                    "通过",
                    data["time"],
                    stamp,
                    path.relative_to(DOCS).as_posix(),
                )
            )
    check(len({row[1:3] for row in expected}) == total, "Repeated test across suites")
    check(Counter(expected) == Counter(current), "JUnit and CSV mismatch")
    check(
        summary["suites"] == counts and all(type(n) is int for n in summary["suites"].values()),
        "Suite totals",
    )
    check(
        summary["regression"] == REGRESSION
        and summary["added"] == len(added)
        and summary["passed"] == total,
        "Summary test counts",
    )
    print("PASS", REGRESSION, "+", len(added), "cases in", len(files), "suites")


def browser(summary):
    expected = names("live-browser.json")
    for path in (HERE / "browser/result.json", HERE / "installed-browser.json"):
        data = load(path)
        check(
            data["group"] == "live"
            and data["simulated"]
            and data["passed"]
            and sorted(data["notes"]) == expected
            and not data["http"]
            and not data["errors"],
            "UI checks",
        )
        layouts = data["layouts"]
        check(
            len(layouts) == 8
            and {(r["p"], r["width"]) for r in layouts}
            == {(p, w) for p in ("summary", "proof") for w in (1360, 768, 360, 320)}
            and all(0 <= r["overflow"] <= 1 for r in layouts),
            "Layouts",
        )
    for group in ("field", "identity", "manage", "layout"):
        data = load(HERE / (group + "-browser.json"))
        previous = (
            names(group + "-browser.json")
            if group in ("field", "identity")
            else sorted(
                load(DOCS / "evidence-fault" / "workbench/browser" / group / "result.json")["notes"]
            )
        )
        check(
            data["group"] == group
            and data["passed"]
            and data["simulated"]
            and not data["errors"]
            and not data["http"]
            and sorted(data["notes"]) == previous
            and len(previous) == summary["browser"][group]
            and all(0 <= r["overflow"] <= 1 for r in data["layouts"]),
            "Browser: " + group,
        )
    check(len(expected) == summary["browser"]["live"], "Browser count")
    print("PASS browser", summary["browser"], "and independent installation")


def samples(summary):
    root = HERE / "run"

    def sha(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    check(sha(root / "summary.json") == summary["report_sha256"], "Pin mismatch")
    report = load(root / "summary.json")["report"]
    check(
        report["state"] == "STOPPED"
        and report["station"] == "ST-03"
        and report["simulated"]
        and report["serial_simulated"]
        and report["camera_simulated"]
        and not report["field_signed"]
        and not report["production_open"]
        and report["attempts"] == 4
        and report["verified"] == report["blocked"] == 2
        and report["interrupted"] == 0
        and report["elapsed_ms"] >= 210000
        and report["recoveries"] >= 4
        and not report["hold"]
        and len(report["rows"]) == 4
        and all(report[k] == v for k, v in summary["run"].items()),
        "Simulation",
    )
    check(
        [r["reason"] for r in reversed(report["rows"])] == ["SERIAL_CHECK", "", "CAMERA_CHECK", ""],
        "Outcomes",
    )
    with closing(
        sqlite3.connect((root / "journal.sqlite3").as_uri() + "?mode=ro&immutable=1", uri=True)
    ) as db:
        events = db.execute("select seq,data,hash from events order by seq").fetchall()
    prev = "0" * 64
    pins = {}
    for i, (seq, raw, token) in enumerate(events, 1):
        entry = json.loads(raw, object_pairs_hook=unique)
        check(
            seq == entry["seq"] == i and prev == entry["prev"] and hashlib.sha256(raw).hexdigest() == token,
            "Event link",
        )
        prev = token
        if entry["kind"] == "FINISH":
            body = entry["body"]
            check(body["row"] in report["rows"], "Outcome row")
            pins[body["row"]["attempt"]] = body["pin"]
    check(report["events"] == len(events) and report["head"] == prev and len(pins) == 4, "Journal tail")
    for r in report["rows"]:
        folder = root / "attempts" / r["attempt"]
        check(sha(folder / "attempt.json") == pins[r["attempt"]], "Attempt bytes")
        attempt = load(folder / "attempt.json")["report"]
        check(
            attempt["attempt"] == r["attempt"] and attempt["passed"] == (r["state"] == "VERIFIED"),
            "Attempt identity",
        )
        check(attempt["scanned"] == (folder / "scan.json").exists(), "Scan present")
        if attempt["scanned"]:
            check(load(folder / "scan.json") == dict(attempt=r["attempt"], at=attempt["scan_at"]), "Scan")
        for view in ("top", "side"):
            clip = folder / "clips" / (view + ".ts")
            check((sha(clip) if clip.exists() else "") == r[view], "Capture bytes")
        e = folder / "evidence"
        if r["reason"]:
            check(
                not e.exists()
                and not r["receipt"]
                and not r["manifest"]
                and not attempt["lane"]
                and r["state"] == "BLOCKED",
                "Blocked job entered business lane",
            )
            continue
        check(sha(e / "manifest.json") == r["manifest"] and r["net_g"] == 1800, "Manifest")
        manifest = load(e / "manifest.json")
        receipt = load(e / "receipt.json")["body"]
        check(
            receipt["receipt_id"] == r["receipt"]
            and receipt["manifest_sha256"] == r["manifest"]
            and receipt["evidence_id"] == manifest["evidence_id"],
            "Receipt binding",
        )
        paths = {"FRAME": e / "lock.png", "SEAL": e / "terminal.png", "TRACE": e / "trace.json"}
        check(len(manifest["assets"]) == len(receipt["objects"]) == 5, "Asset count")
        for asset, obj in zip(manifest["assets"], receipt["objects"], strict=True):
            path = (
                folder / "clips" / (asset["view"] + ".ts")
                if asset["role"] == "VIDEO"
                else paths[asset["role"]]
            )
            check(
                sha(path) == asset["sha256"] == obj["sha256"]
                and asset["asset_id"] == obj["asset_id"]
                and path.stat().st_size == asset["bytes"] == obj["bytes"],
                "Signed object",
            )
    day = load(HERE / "device-day.json")
    check(
        day["virtual_clock"]
        and day["simulated"]
        and not day["physical_usb"]
        and day["seconds"]
        == day["polls"]
        == sum(day["states"].values())
        == summary["virtual_seconds"]
        == 86400
        and day["max_retry_ms"] == 8000
        and day["final"]["ready"]
        and day["final"]["rebinds"] == 2
        and sum(e["state"] == "OFFLINE" for e in day["events"]) == 34,
        "Device day",
    )
    print("PASS simulation journal, captures, receipt references and virtual day")


def main():
    manifest = hashes("sha256", HERE)
    files = {
        p.relative_to(HERE).as_posix()
        for p in HERE.rglob("*")
        if p.is_file() and p != HERE / "sha256.json" and "__pycache__" not in p.parts and p.suffix != ".pyc"
    }
    check(files == manifest, "Unlisted evidence")
    inputs = hashes("inputs", ROOT)
    documents = hashes("documents", ROOT)
    check(
        documents
        == {
            "README.md",
            "docs/原片入链与工位常驻服务.md",
            "docs/原片入链与工位常驻服务验收明细.csv",
            "docs/工位常驻服务现场复验记录表.csv",
        },
        "Delivery guides",
    )
    check(
        {
            "station-service.cmd",
            "verify-live.cmd",
            "tools/verify_live.py",
            "pilot/live_service.py",
            "pilot/live_log.py",
            "pilot/live_lane.py",
            "pilot/live_devices.py",
            "console/LiveRecord.vue",
            "tests/live-ui.cjs",
            "tests/fixtures/acceptance-live.json",
            "field-station.cmd",
            "verify-field.cmd",
            "config/field-serial.lock",
            "pilot/field_station.py",
            "console/FieldRecord.vue",
            "tests/field-ui.cjs",
            "tests/fixtures/acceptance-field.json",
        }
        <= inputs,
        "Field inputs",
    )
    summary = load(HERE / "summary.json")
    check(
        summary["simulated"]
        and not summary["field_signed"]
        and not summary["production_open"]
        and not any(summary[k] for k in ["failures", "errors", "skipped"]),
        "Summary",
    )
    inventories(summary, inputs)
    check(
        junit(HERE / "d24.xml")[2] == [("tests.test_workflow24", "test_D24_approved_sandbox_decision")],
        "D24 recheck",
    )
    check(
        load(HERE / "initial.json") == summary["initial"]
        and summary["initial"]["root_cause_confirmed"] is False,
        "Initial result",
    )
    check(
        summary["installation_checked"]
        and "PASS independent UI" in (HERE / "installation.txt").read_text("utf8"),
        "Install",
    )
    browser(summary)
    samples(summary)


if __name__ == "__main__":
    main()

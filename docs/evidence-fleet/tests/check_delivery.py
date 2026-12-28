"""Offline check of release inputs, four-station handoff records and the full previous case inventory."""

import csv
import hashlib
import json
import math
import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[3]
DOCS = ROOT / "docs"
BASE = DOCS / "evidence-live"
HERE = DOCS / "evidence-fleet"
FIXTURES = ROOT / "tests/fixtures"
REGRESSION = 2014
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
    previous = read_csv("原片入链与工位常驻服务验收明细.csv")
    current = read_csv("多工位协同与集中监控验收明细.csv")
    added = names("acceptance-fleet.json")
    total = REGRESSION + len(added)
    check(len(previous) == REGRESSION and len(current) == total, "CSV totals")
    check(
        Counter(row[:3] for row in previous) == Counter(row[:3] for row in current[:REGRESSION]),
        "Previous CSV scope changed",
    )
    baseline = {path.stem: path for path in (BASE / "tests").glob("*.xml")}
    labels = {Path(row[6]).stem: row[0] for row in previous}
    check(len(baseline) == 19 and set(labels) == set(baseline), "Previous suite list")
    labels["fleet"] = current[REGRESSION][0]
    files = {path.stem: path for path in (HERE / "tests").glob("*.xml")}
    check(set(files) == set(labels) and len(files) == 20, "Delivered suite list")
    expected = []
    counts = {}
    for name, path in files.items():
        stamp, cases, keys = junit(path)
        if name in baseline:
            check(junit(baseline[name])[2] == keys, "Previous case mismatch: " + name)
        else:
            check(sorted(k.replace(".", "/") + ".py::" + n for k, n in keys) == added, "New case inventory")
            check(all(module.startswith("tests.fleet_") for module, _ in keys), "New test modules")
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
    expected = names("fleet-browser.json")
    live = names("live-browser.json")
    counts = {"fleet": len(expected)}
    for path in (HERE / "browser/result.json", HERE / "installed-browser.json"):
        data = load(path)
        check(
            data["group"] == "fleet"
            and data["simulated"] is data["passed"] is True
            and sorted(data["notes"]) == expected
            and data["expected"] == [[409, "/fleet/actions"]]
            and data["http"] == data["errors"] == [],
            "Fleet UI checks: " + path.name,
        )
        layouts = data["layouts"]
        check(
            len(layouts) == 8
            and {(r["p"], r["width"]) for r in layouts}
            == {(p, w) for p in ("board", "alerts") for w in (1360, 768, 360, 320)}
            and all(0 <= r["overflow"] <= 1 for r in layouts),
            "Fleet layouts",
        )
    for panel in ("board", "alerts"):
        for width in (1360, 360):
            shot = HERE / "browser" / f"{panel}-{width}.png"
            check(shot.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"), "Screenshot: " + shot.name)
    for group in ("live", "manage", "layout", "floor"):
        name = group + "-browser.json"
        data = load(HERE / name)
        if group == "floor":
            previous = load(DOCS / "evidence-fault/workbench/browser/floor/result.json")
        else:
            previous = load(BASE / ("browser/result.json" if group == "live" else name))
        notes = live if group == "live" else sorted(previous["notes"])
        counts[group] = len(notes)
        check(
            data["group"] == group
            and data["passed"] is data["simulated"] is True
            and data["errors"] == data["http"] == []
            and sorted(data["notes"]) == notes
            and len(set(notes)) == len(notes)
            and Counter((r.get("d"), r["p"], r["width"]) for r in data["layouts"])
            == Counter((r.get("d"), r["p"], r["width"]) for r in previous["layouts"])
            and all(0 <= r["overflow"] <= 1 for r in data["layouts"]),
            "Browser: " + group,
        )
    check(counts == summary["browser"], "Browser counts")
    print("PASS browser", counts, "and independent installation")


def followup():
    probes = {
        ("tests.p2_runtime", "test_T18_02_manual_when_disabled"),
        ("tests.p3_migration", "test_T17_03_graph_parity_with_retractions"),
        ("tests.fault_runtime", "test_h09_local_probe_is_nonpublishing[graph]"),
    }
    for n in (1, 2):
        check(set(junit(HERE / f"reprobe{n}.xml")[2]) == probes, "Follow-up case list")
    print("PASS two independent follow-up runs, three cases each")


def station_link():
    data = load(HERE / "station-link.json")
    entries = data["records"]
    check(data["simulated"] is True and data["production_open"] is False, "Mode")
    check(type(data["attempts"]) is int and data["attempts"] == 0, "Unexpected service command")
    check([p["state"] for p in entries] == ["READY", "OFFLINE", "READY", "STOPPED"], "Service status")
    check(all(type(p[k]) is int and p[k] >= 0 for p in entries for k in ("seq", "epoch")), "Counter type")
    check(entries[0]["seq"] > 0 and entries[0]["stages"] == {}, "Initial report")
    prior = entries[0]
    for entry in entries[1:]:
        check(entry["seq"] > prior["seq"] and entry["epoch"] >= prior["epoch"], "Stale status")
        check(entry["stages"] == {"ST-03": "HOLD", "RC-02": "CAPTURING"}, "Interruption scope")
        prior = entry
    check(entries[2]["epoch"] > entries[0]["epoch"], "Connection generation")
    print("PASS isolated ST-03 service and HTTP workbench")


def handoff():
    sample = load(HERE / "handoff.json")
    check(
        sample["version"] == "fleet/1"
        and sample["warehouse"] == "WH1"
        and sample["simulated"] is True
        and sample["production_open"] is sample["field_signed"] is False
        and not {"commands", "archive", "signals", "seen", "generation"}.intersection(sample),
        "Handoff scope",
    )
    lanes = {"ST-03": "SHIP", "ST-04": "SHIP", "RC-02": "RETURN", "RC-03": "RETURN"}
    stations = sample["stations"]
    check(
        len(stations) == len(lanes)
        and {s["station"]: s["kind"] for s in stations} == lanes
        and all(
            s["primary"] is (s["station"] in {"ST-03", "RC-02"})
            and s["ready"] is s["online"] is True
            and s["busy"] is False
            and s["owner"]
            and not s["job"]
            and not s["issues"]
            and s["scenario"] == "NORMAL"
            and s["standby"] != s["station"]
            and lanes.get(s["standby"]) == s["kind"]
            for s in stations
        ),
        "Primary and standby station availability",
    )
    check(len(sample["jobs"]) == len(sample["alerts"]) == 1, "Single transfer and alert")
    job, alert = sample["jobs"][0], sample["alerts"][0]
    check(
        re.fullmatch("[0-9a-f]{32}", job["id"])
        and job["parcel"] == "SIM-CASE-001"
        and job["kind"] == "SHIP"
        and job["station"] == "ST-04"
        and job["stage"] == "DONE"
        and job["actor"] == "manager8",
        "Completed transfer",
    )
    check(
        re.fullmatch("[0-9a-f]{32}", alert["id"])
        and alert["id"] != job["id"]
        and alert["station"] == "ST-03"
        and alert["code"] == "CAMERA"
        and alert["level"] == "STOP"
        and alert["claimed"] == "approver8"
        and alert["cleared"] is alert["closed"] is True
        and type(alert["count"]) is int
        and alert["count"] >= 1,
        "Resolved camera interruption",
    )
    source, target = "ST-03", "ST-04"
    manager, peer, system = "manager8", "approver8", "system"
    trail = [
        (manager, "assign", source),
        (manager, "start", source),
        (peer, "scenario", source),
        (system, "detect", source),
        (system, "hold", source),
        (peer, "claim", source),
        (manager, "review", source),
        (manager, "transfer", target),
        (manager, "scenario", source),
        (system, "clear", source),
        (peer, "close", source),
        (manager, "start", target),
        (manager, "finish", target),
    ]
    events = sample["events"][::-1]
    check(
        len(events) == sample["revision"] == len(trail)
        and [(e["actor"], e["action"], e["station"]) for e in events] == trail,
        "Transfer order and responsible users",
    )
    times = [datetime.fromisoformat(e["at"]) for e in events]
    check(
        times == sorted(times)
        and alert["first"] == events[3]["at"]
        and times[3] <= datetime.fromisoformat(alert["last"]) <= times[9]
        and job["at"] == events[-1]["at"] == sample["at"]
        and job["parcel"] == events[0]["detail"] == events[-1]["detail"]
        and events[2]["detail"] == "CAMERA"
        and events[8]["detail"] == "NORMAL"
        and events[7]["detail"].startswith(job["parcel"] + " · ST-03 → ST-04 · "),
        "Transfer timestamps and parcel references",
    )
    print("PASS WH1 simulated camera interruption, review, transfer and alert closure")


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
            "docs/多工位协同与集中监控.md",
            "docs/多工位协同与集中监控验收明细.csv",
            "docs/多工位现场复验记录表.csv",
        },
        "Delivery guides",
    )
    check(
        {
            "verify-fleet.cmd",
            "tools/verify_fleet.py",
            "pilot/__main__.py",
            "pilot/identity.py",
            "pilot/persist_service.py",
            "pilot/fleet.py",
            "pilot/fleet_link.py",
            "pilot/fleet_model.py",
            "pilot/fleet_signals.py",
            "console/FleetDesk.vue",
            "console/ManageDesk.vue",
            "console/fleet.ts",
            "console/fleet.css",
            "tests/fleet-ui.cjs",
            "tests/fixtures/acceptance-fleet.json",
            "tests/fixtures/fleet-browser.json",
            "tests/fixtures/live-browser.json",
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
        "Station and fleet inputs",
    )
    summary = load(HERE / "summary.json")
    check(
        summary["simulated"] is True
        and summary["field_signed"] is False
        and summary["production_open"] is False
        and all(type(summary[k]) is int and summary[k] == 0 for k in ("failures", "errors", "skipped")),
        "Summary",
    )
    inventories(summary, inputs)
    check(
        summary["installation_checked"]
        and "PASS independent UI" in (HERE / "installation.txt").read_text("utf8"),
        "Install",
    )
    browser(summary)
    handoff()
    station_link()
    followup()


if __name__ == "__main__":
    main()

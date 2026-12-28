"""Offline check of release inputs, the ST-03 pilot and the full previous case inventory."""

import csv
import hashlib
import json
import math
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[3]
DOCS = ROOT / "docs"
BASE = DOCS / "evidence-readiness"
HERE = DOCS / "evidence-field"
FIXTURES = ROOT / "tests/fixtures"
REGRESSION = 1692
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
    previous = read_csv("交付前全系统审查验收明细.csv")
    current = read_csv("单工位硬件接入与试运行验收明细.csv")
    added = names("acceptance-field.json")
    total = REGRESSION + len(added)
    check(len(previous) == REGRESSION and len(current) == total, "CSV totals")
    check(
        Counter(row[:3] for row in previous) == Counter(row[:3] for row in current[:REGRESSION]),
        "Readiness CSV scope changed",
    )
    baseline = {path.stem: path for path in (BASE / "tests").glob("*.xml")}
    labels = {Path(row[6]).stem: row[0] for row in previous}
    check(len(baseline) == 17 and set(labels) == set(baseline), "Readiness suite list")
    labels["field"] = current[REGRESSION][0]
    files = {path.stem: path for path in (HERE / "tests").glob("*.xml")}
    check(set(files) == set(labels) and len(files) == 18, "Delivered suite list")
    expected = []
    counts = {}
    for name, path in files.items():
        stamp, cases, keys = junit(path)
        if name in baseline:
            check(junit(baseline[name])[2] == keys, "Readiness case mismatch: " + name)
        else:
            check(sorted(k.replace(".", "/") + ".py::" + n for k, n in keys) == added, "New case inventory")
            check(all(module.startswith("tests.field_") for module, _ in keys), "New test modules")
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
    expected = names("field-browser.json")
    for path in (HERE / "browser/result.json", HERE / "installed-browser.json"):
        data = load(path)
        check(
            data["group"] == "field"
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
            == {(p, w) for p in ("ok", "failed") for w in (1360, 768, 360, 320)}
            and all(0 <= r["overflow"] <= 1 for r in layouts),
            "Layouts",
        )
    for group in ("identity", "manage", "layout"):
        data = load(HERE / (group + "-browser.json"))
        previous = (
            names("identity-browser.json")
            if group == "identity"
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
    check(len(expected) == summary["browser"]["field"], "Browser count")
    print("PASS browser", summary["browser"], "and independent installation")


def samples(summary):
    for name in ("ok", "failed", "drift"):
        root = HERE / "samples" / name
        data = load(root / "report.json")["report"]
        check(
            hashlib.sha256((root / "report.json").read_bytes()).hexdigest() == summary["reports"][name],
            "Report digest " + name,
        )
        check(
            data["simulated"]
            and not data["field_signed"]
            and not data["production_open"]
            and data["camera_simulated"]
            and data["serial_simulated"]
            and data["station"] == "ST-03",
            "Simulation flags",
        )
        check(data["passed"] == (name == "ok"), "Trial outcome")
        if name == "drift":
            check(
                "SCALE_DRIFT" in data["issues"]
                and not data["scanned"]
                and not data["files"]
                and data["lane"] is None,
                "Missing drift stop",
            )
            continue
        streams = data["camera"]["streams"]
        check([s["role"] for s in streams] == ["top", "side"], "Two views")
        for row in streams:
            filename = row["role"] + ".ts"
            check(
                row["verified"]
                and hashlib.sha256((root / "clips" / filename).read_bytes()).hexdigest()
                == row["sha256"]
                == data["files"][filename],
                "Video bytes",
            )
        if name == "failed":
            check(any("缺帧" in k for k in data["issues"]) and data["lane"] is None, "Missing camera stop")
        else:
            e = data["lane"]["evidence"]
            check(
                data["lane"]["passed"]
                and e["locked_g"] == 2280
                and e["net_g"] == 1800
                and e["receipts"] == e["used"] == 1
                and e["remaining"] == e["pending"] == 0
                and e["next_blocked"] == "TRIAL_LIMIT"
                and len(data["serial"]["calibration"]) == 6
                and all(s["first_ms"] <= 1000 and s["frames"] == 20 for s in streams),
                "Test parcel",
            )
    print("PASS measured simulation, two expected stops, clip hashes")


def main():
    manifest = hashes("sha256", HERE)
    files = {
        p.relative_to(HERE).as_posix()
        for p in HERE.rglob("*")
        if p.is_file() and p != HERE / "sha256.json" and "__pycache__" not in p.parts and p.suffix != ".pyc"
    }
    check(files == manifest, "Unlisted evidence")
    inputs = hashes("inputs", ROOT)
    check(
        {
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
    for n in range(1, 4):
        keys = junit(HERE / f"d29-{n}.xml")[2]
        check(len(keys) == 1 and keys[0][1] == "test_D29_parallel_manual", "D29 recheck")
    browser(summary)
    samples(summary)


if __name__ == "__main__":
    main()

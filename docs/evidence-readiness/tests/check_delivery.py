"""Offline check of release inputs, the H09 regression, new cases and simulated exercises."""

import csv
import hashlib
import json
import math
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[3]
DOCS = ROOT / "docs"
BASE = DOCS / "evidence-fault"
HERE = DOCS / "evidence-readiness"
FIXTURES = ROOT / "tests/fixtures"
REGRESSION = 1634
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
    previous = read_csv("H09组件故障隔离与降级恢复验收明细.csv")
    current = read_csv("交付前全系统审查验收明细.csv")
    added = names("acceptance-readiness.json")
    total = REGRESSION + len(added)
    check(len(previous) == REGRESSION and len(current) == total, "CSV totals")
    check(
        Counter(row[:3] for row in previous) == Counter(row[:3] for row in current[:REGRESSION]),
        "H09 CSV scope changed",
    )
    baseline = {path.stem: path for path in (BASE / "tests").glob("*.xml")}
    labels = {Path(row[6]).stem: row[0] for row in previous}
    check(len(baseline) == 16 and set(labels) == set(baseline), "H09 suite list")
    labels["readiness"] = current[REGRESSION][0]
    files = {path.stem: path for path in (HERE / "tests").glob("*.xml")}
    check(set(files) == set(labels) and len(files) == 17, "Delivered suite list")
    expected = []
    counts = {}
    for name, path in files.items():
        stamp, cases, keys = junit(path)
        if name in baseline:
            check(junit(baseline[name])[2] == keys, "H09 case mismatch: " + name)
        else:
            check(sorted(item for _, item in keys) == added, "New case inventory")
            check(all(module.startswith("tests.readiness_") for module, _ in keys), "New test modules")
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
    result = load(HERE / "browser/result.json")
    expected = names("readiness-browser.json")
    check(
        result["group"] == "readiness"
        and result["simulated"] is True
        and result["passed"] is True
        and result["errors"] == []
        and result["http"] == []
        and result["expected"] == [[401, "/identity/me"]]
        and sorted(result["notes"]) == expected
        and summary["browser_steps"] == len(expected),
        "Browser result or inventory",
    )
    layouts = result["layouts"]
    targets = {(p, w) for p in ("pending", "accepted") for w in (1360, 768, 360, 320)}
    check(
        len(layouts) == len(targets) == summary["layouts"]
        and {(row["p"], row["width"]) for row in layouts} == targets
        and all(type(row["overflow"]) is int and 0 <= row["overflow"] <= 1 for row in layouts),
        "Missing or overflowing layout",
    )
    for state, width in targets:
        name = f"{state}-{width}"
        check("intake-" + name in expected, "Layout missing from inventory: " + name)
        if width in (1360, 360):
            path = HERE / "browser" / (name + ".png")
            with path.open("rb") as fp:
                header = fp.read(24)
            check(
                header[:8] == b"\x89PNG\r\n\x1a\n"
                and header[12:16] == b"IHDR"
                and int.from_bytes(header[16:20], "big") in (width, width + 1)
                and int.from_bytes(header[20:24], "big") > 0,
                "Screenshot dimensions: " + path.name,
            )
    installed = load(HERE / "installed-browser.json")
    check(
        installed["passed"]
        and installed["simulated"]
        and installed["group"] == "readiness"
        and not installed["http"]
        and not installed["errors"]
        and installed["expected"] == result["expected"]
        and sorted(installed["notes"]) == expected
        and len(installed["layouts"]) == len(targets)
        and {(v["p"], v["width"]) for v in installed["layouts"]} == targets
        and all(0 <= v["overflow"] <= 1 for v in installed["layouts"]),
        "Installed UI differs from the regression baseline",
    )
    previous_cases = load(BASE / "workbench/browser/cases/result.json")
    for group, keys in [("cases", previous_cases["notes"]), ("identity", names("identity-browser.json"))]:
        data = load(HERE / (group + "-browser.json"))
        check(
            data["passed"]
            and data["simulated"]
            and data["group"] == group
            and not data["http"]
            and not data["errors"]
            and sorted(data["notes"]) == sorted(keys)
            and all(0 <= v["overflow"] <= 1 for v in data["layouts"]),
            "Failed browser regression: " + group,
        )
    print(
        "PASS",
        len(expected),
        "browser checks,",
        len(layouts),
        "layouts, independent install and account/case UI",
    )


def main():
    manifest = hashes("sha256", HERE)
    files = {
        p.relative_to(HERE).as_posix()
        for p in HERE.rglob("*")
        if p.is_file() and p != HERE / "sha256.json" and "__pycache__" not in p.parts and p.suffix != ".pyc"
    }
    check(files == manifest, "Evidence files missing or unlisted")
    inputs = hashes("inputs", ROOT)
    check(
        {
            "tests/readiness-ui.cjs",
            "tests/fixtures/readiness-browser.json",
            "tests/fixtures/acceptance-readiness.json",
        }
        <= inputs,
        "Readiness inputs",
    )
    summary = load(HERE / "summary.json")
    check(
        summary["simulated"] is True
        and summary["production_open"] is False
        and summary["field_signed"] is False,
        "Simulation flags",
    )
    check(
        all(type(summary[k]) is int and summary[k] == 0 for k in ("failures", "errors", "skipped")),
        "Summary status",
    )
    inventories(summary, inputs)
    browser(summary)
    soak = load(HERE / "soak.json")
    check(
        soak["simulated"] is True
        and soak["passed"] is True
        and type(soak["cycles"]) is int
        and soak["cycles"] >= 3
        and type(soak["worker_errors"]) is int
        and soak["worker_errors"] == 0,
        "Simulated lifecycle exercise",
    )
    check(
        soak["automatic_backup_observed"]
        and soak["same_receipt"]
        and soak["same_stamp_request"]
        and len(soak["sessions"]) == soak["cycles"]
        and all(
            not row["running_workers"]
            and row["receipt_count"] == row["timestamp_attempts"] == 1
            and row["poll_rounds"] >= 10
            and row["backups_retained"] == 2
            for row in soak["sessions"]
        ),
        "Unverified worker shutdown or backup rotation",
    )
    targeted = junit(HERE / "targeted.xml")[2]
    history = {key for path in (BASE / "tests").glob("*.xml") for key in junit(path)[2]}
    check(len(targeted) == summary["targeted"] and set(targeted) <= history, "Supplementary regression")
    print("PASS", soak["cycles"], "cycles, no worker errors,", len(targeted), "targeted rechecks")


if __name__ == "__main__":
    main()

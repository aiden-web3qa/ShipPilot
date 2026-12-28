"""Recheck H09 source, regression, installation and signed records without starting services."""

import csv
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
DOCS = ROOT / "docs"
EVIDENCE = DOCS / "evidence-fault"
LABEL = "H09组件故障隔离与降级恢复"


def load(path):
    return json.loads(path.read_bytes())


def check(ok, label):
    if not ok:
        raise RuntimeError(label)


def hashes(name, base):
    index = load(EVIDENCE / (name + ".json"))
    check(index, name + " empty")
    for key, value in index.items():
        target = (base / key).resolve()
        check(
            target.is_relative_to(base)
            and target.is_file()
            and hashlib.sha256(target.read_bytes()).hexdigest() == value,
            key,
        )
    print("PASS", name, len(index))
    return index


def rows(name):
    with (DOCS / name).open(encoding="utf-8-sig", newline="") as fp:
        return list(csv.reader(fp))[1:]


def inventories(summary):
    previous = rows("H08试点与班次管理验收明细.csv")
    current = rows(LABEL + "验收明细.csv")
    regression = sorted(r[:3] for r in current if r[0] != LABEL)
    check(len(regression) == 1515 and regression == sorted(r[:3] for r in previous), "regression")
    fault = load(ROOT / "tests/fixtures/acceptance-fault.json")
    check(len(set(fault)) == len(fault) > 0, "fault inventory")
    total = 1515 + len(fault)
    check(len(current) == total and all(len(r) == 7 and r[3] == "通过" for r in current), "CSV")
    check(summary["regression"] == 1515 and summary["fault_tests"] == len(fault), "scope")
    check(summary["suites"] == dict(Counter(r[0] for r in current)), "suites")
    check(sum(summary["suites"].values()) == summary["passed"] == total, "totals")
    check(not any(summary[k] for k in ("errors", "failures", "skipped")), "test status")
    labels = {Path(row[6]).stem: row[0] for row in previous}
    labels["fault"] = LABEL
    files = list((EVIDENCE / "tests").glob("*.xml"))
    check(set(labels) == {p.stem for p in files}, "suite names")
    actual = []
    for path in files:
        suites = list(ElementTree.parse(path).iter("testsuite"))
        check(len(suites) == 1, path.name)
        suite = suites[0]
        cases = list(suite.iter("testcase"))
        check(len(cases) == int(suite.attrib["tests"]) and all(not list(t) for t in cases), path.name)
        check(all(int(suite.attrib[k]) == 0 for k in ("failures", "errors", "skipped")), path.name)
        check(
            sorted(t.attrib["name"] for t in cases)
            == sorted(load(ROOT / "tests/fixtures" / ("acceptance-" + path.stem + ".json"))),
            path.name,
        )
        for case in cases:
            module = case.attrib["classname"].replace(".", "/") + ".py"
            check((ROOT / module).is_file(), module)
            actual.append(
                [
                    labels[path.stem],
                    module,
                    case.attrib["name"],
                    "通过",
                    case.attrib["time"],
                    suite.attrib["timestamp"],
                    path.relative_to(DOCS).as_posix(),
                ]
            )
    check(len({(r[1], r[2]) for r in actual}) == len(actual) == total, "unique tests")
    check(sorted(actual) == sorted(current), "JUnit and CSV mismatch")
    return len(fault)


def signed(summary):
    from pilot.switch_runtime import catalog
    from pilot.verify_report import verify
    from tools import verify_continuity, verify_fault, verify_switch, verify_trial

    reports = summary["signed_reports"]
    prior = load(DOCS / "evidence-trial/summary.json")["signed_reports"]
    extra = {"fault/browser/fault/export.json", "fault/flow/recovered.json"}
    check(len(reports) == 30 and set(reports) == set(prior) | extra, "signed report inventory")
    for name, meta in reports.items():
        check(verify(load(EVIDENCE / name), meta["fingerprint"]) == meta["sha256"], name)
    for name, module, expected in (
        ("continuity", verify_continuity, 68),
        ("switch", verify_switch, 96),
        ("trial", verify_trial, 89),
        ("fault", verify_fault, summary["fault_browser_steps"]),
    ):
        check(module.verify_browser(EVIDENCE / name) == expected, name + " browser")
        for path, meta in module.verify_reports(EVIDENCE / name).items():
            check(reports[name + "/" + path] == meta, path)
    verify_fault.verify_fallback(EVIDENCE)
    check(verify_fault.verify_stamp(EVIDENCE / "fault") == summary["fault_stamp"], "stamp evidence")
    print("PASS simulated stamp, same request and explicit retry")
    components = catalog()
    check(
        len(components) == 4
        and all(c["ok"] for c in components)
        and components == load(EVIDENCE / "components.json"),
        "signed components",
    )
    installed = load(EVIDENCE / "tests/installed-browser.json")
    packet = load(EVIDENCE / "tests/installed-export.json")
    verify_fault.verify_browser_result(installed, packet)
    check(len(installed["layouts"]) == summary["fault_layouts"], "layouts")
    check(len(installed["notes"]) == summary["fault_browser_steps"], "steps")
    print("PASS signed reports", len(reports), "and separate installed-browser export")


def main():
    check(Path.cwd().resolve() == ROOT, "Run from ship-pilot")
    manifest = hashes("sha256", EVIDENCE)
    inputs = hashes("inputs", ROOT)
    check(
        {
            "tools/verify_fault.py",
            "tests/fixtures/fault-browser.json",
            "tools/verify_trial.py",
            "tests/fixtures/acceptance-trial.json",
            "verify-trial.cmd",
            "tests/fixtures/acceptance-fault.json",
            "verify-fault.cmd",
            "tests/fault-ui.cjs",
        }
        <= set(inputs),
        "fault inputs",
    )
    files = {
        path.relative_to(EVIDENCE).as_posix()
        for path in EVIDENCE.rglob("*")
        if path.is_file()
        and path != EVIDENCE / "sha256.json"
        and "__pycache__" not in path.parts
        and path.suffix != ".pyc"
    }
    check(set(manifest) == files, "evidence files")
    summary = load(EVIDENCE / "summary.json")
    check(summary["simulated"] and not summary["production_open"] and not summary["field_signed"], "mode")
    check(
        summary["installation"]["inputs"] == len(inputs) and all(summary["installation"].values()),
        "installation",
    )
    installed = (EVIDENCE / "tests/installation.txt").read_text("utf8")
    for item in (
        "prepare offline",
        "new environment",
        "second launch",
        "trial supervisor state after first launch",
        "trial supervisor state after restart",
        "fault admin state after first launch",
        "fault admin state after restart",
        "fault isolation persisted, proposal invalidated, probed again and recovered",
        "persistent workspace restart",
        "clean H09",
    ):
        check("PASS " + item in installed, item)
    count = inventories(summary)
    signed(summary)
    print(
        "PASS 1515 +",
        count,
        "tests,",
        summary["fault_browser_steps"],
        "browser checks,",
        summary["fault_layouts"],
        "layouts",
    )


if __name__ == "__main__":
    main()

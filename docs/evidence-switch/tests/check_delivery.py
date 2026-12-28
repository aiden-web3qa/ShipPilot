"""Recheck packaged traces from the project directory. Does not start services."""

import csv
import hashlib
import json
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

sys.dont_write_bytecode = True
root = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(root))


def load(path):
    return json.loads(path.read_bytes())


def check(ok, label):
    if not ok:
        raise RuntimeError(label)


def main():
    from pilot.verify_report import verify
    from tools.verify_continuity import verify_browser, verify_reports

    check(Path.cwd().resolve() == root, "Run from ship-pilot")
    d = root / "docs/evidence-switch"
    summary = load(d / "summary.json")
    for name, base in [("inputs", root), ("sha256", d)]:
        hashes = load(d / (name + ".json"))
        for key, value in hashes.items():
            target = (base / key).resolve()
            check(
                target.is_relative_to(base) and hashlib.sha256(target.read_bytes()).hexdigest() == value,
                key,
            )
        print("PASS", name, len(hashes))
    reports = summary["signed_reports"]
    check(len(reports) == 26, "report count")
    for name, meta in reports.items():
        check(verify(load(d / name), meta["fingerprint"]) == meta["sha256"], name)
    check(
        verify_browser(d / "continuity") == 68 and len(verify_reports(d / "continuity")) == 4, "continuity"
    )
    from pilot.switch_runtime import catalog
    from tools.verify_switch import verify_browser as verify_rollout
    from tools.verify_switch import verify_reports as verify_transitions

    components = catalog()
    check(
        len(components) == 4
        and all(c["ok"] for c in components)
        and components == load(d / "components.json"),
        "signed components",
    )
    check(verify_rollout(d / "switch") == 96 and len(verify_transitions(d / "switch")) == 5, "switch")
    print("PASS signed reports", len(reports))
    with (root / "docs/H07服务停用与安全回滚验收明细.csv").open(encoding="utf-8-sig", newline="") as fp:
        rows = list(csv.reader(fp))[1:]
    check(len(rows) == 1409 and all(r[3] == "通过" for r in rows), "CSV")
    actual = []
    for path in (d / "tests").glob("*.xml"):
        cases = list(ET.parse(path).iter("testcase"))
        check(all(not list(t) for t in cases), path.name)
        check(
            sorted(t.attrib["name"] for t in cases)
            == sorted(load(root / "tests/fixtures" / ("acceptance-" + path.stem + ".json"))),
            path.name,
        )
        actual.extend(
            (
                t.attrib["classname"].replace(".", "/") + ".py",
                t.attrib["name"],
                t.attrib["time"],
                path.relative_to(root / "docs").as_posix(),
            )
            for t in cases
        )
    check(len(actual) == len({r[:2] for r in actual}) == 1409, "unique tests")
    check(sorted(actual) == sorted((r[1], r[2], r[4], r[6]) for r in rows), "test names or times")
    previous = root / "docs/H06逐件对账与隔离恢复验收明细.csv"
    with previous.open(encoding="utf-8-sig", newline="") as fp:
        original = list(csv.reader(fp))[1:]
    regression = sorted(r[:3] for r in rows if r[0] != "H07服务停用与安全回滚")
    check(len(regression) == 1257 and regression == sorted(r[:3] for r in original), "regression")
    check(summary["regression"] == 1257 and summary["switch_tests"] == 152, "scope")
    check(not any(summary[k] for k in ("errors", "failures", "skipped")), "test status")
    check(summary["simulated"] and not summary["production_open"] and not summary["field_signed"], "mode")
    installed = load(d / "tests/installed-browser.json")
    check(
        installed["passed"]
        and not installed["errors"]
        and not installed["http"]
        and sorted(installed["notes"]) == sorted(load(root / "tests/fixtures/switch-browser.json")),
        "installed browser",
    )
    check(sum(summary["suites"].values()) == summary["passed"] == 1409, "totals")
    print("PASS 1257 + 152; 96 browser checkpoints, 15 layouts.")


if __name__ == "__main__":
    main()

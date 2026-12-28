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
    d = root / "docs/evidence-continuity"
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
    check(len(reports) == 20, "report count")
    for name, meta in reports.items():
        check(verify(load(d / name), meta["fingerprint"]) == meta["sha256"], name)
    check(
        verify_browser(d / "continuity") == 68 and len(verify_reports(d / "continuity")) == 4, "continuity"
    )
    print("PASS signed reports", len(reports))
    with (root / "docs/H06逐件对账与隔离恢复验收明细.csv").open(encoding="utf-8-sig", newline="") as fp:
        rows = list(csv.reader(fp))[1:]
    check(len(rows) == 1257 and all(r[3] == "通过" for r in rows), "CSV")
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
    check(len(actual) == len({r[:2] for r in actual}) == 1257, "unique tests")
    check(sorted(actual) == sorted((r[1], r[2], r[4], r[6]) for r in rows), "test names or times")
    check(len([r for r in rows if r[0] != "H06逐件对账与隔离恢复"]) == 1108, "regression")
    check(sum(summary["suites"].values()) == summary["passed"] == 1257, "totals")
    for name, count in [("identity", 130), ("storage", 4)]:
        cases = list(ET.parse(d / "followup" / (name + ".xml")).iter("testcase"))
        check(len(cases) == count and all(not list(t) for t in cases), name)
    print("PASS 1108 + 149; 134 repeated cases excluded. Browser checks 68, layouts 15.")


if __name__ == "__main__":
    main()

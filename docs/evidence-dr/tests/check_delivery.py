"""Verify the delivered service release and test evidence offline with Python 3.12."""

import csv
import json
import math
from collections import Counter
from hashlib import sha256
from pathlib import Path
from xml.etree import ElementTree as ET

HERE = Path(__file__).resolve().parents[1]
DOCS = HERE.parent
ROOT = DOCS.parent
BASE = DOCS / "evidence-network" / "tests"
FIX = ROOT / "tests" / "fixtures"


def check(ok, name):
    if not ok:
        raise RuntimeError("Verification failed: " + str(name))


def load(path):
    return json.loads(path.read_bytes())


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def hashes(name, base):
    items = load(HERE / name)
    for key, expected in items.items():
        path = (base / key).resolve()
        check(
            path.is_file()
            and path.is_relative_to(base)
            and path.relative_to(base).as_posix() == key
            and digest(path) == expected,
            key,
        )
    print("PASS", name, len(items))
    return set(items)


def cases(path):
    tree = ET.parse(path)
    (suite,) = tree.iter("testsuite")
    entries = list(suite.iter("testcase"))
    check(not any(e.tag in ("failure", "error", "skipped") for e in tree.iter()), path)
    check(all(int(suite.attrib[k]) == 0 for k in ("failures", "errors", "skipped")), path)
    check(len(entries) == int(suite.attrib["tests"]) == len(list(tree.iter("testcase"))) > 0, path)
    rows = {}
    for t in entries:
        file = t.attrib["classname"].replace(".", "/") + ".py"
        tag = file + "::" + t.attrib["name"]
        check(file.startswith("tests/") and (ROOT / file).is_file() and tag not in rows, tag)
        seconds = t.attrib["time"]
        check(math.isfinite(float(seconds)) and float(seconds) >= 0, tag)
        rows[tag] = (file, t.attrib["name"], seconds, suite.attrib["timestamp"])
    return rows


def csvrows(path):
    with (DOCS / path).open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.reader(stream))


def history(summary, inputs):
    previous, *old = csvrows("联网与中央服务验收明细.csv")
    header, *current = csvrows("中央服务与灾难恢复验收明细.csv")
    check(previous == header and len(old) == 2431, "old inventory")
    labels = {Path(row[-1]).stem: row[0] for row in old}
    check(len(labels) == 21 and set(labels) == {p.stem for p in BASE.glob("*.xml")}, "prior suites")
    labels["dr"] = "中央服务与灾难恢复"
    expected = []
    total = Counter()
    modules = Counter()
    check(set(labels) == {p.stem for p in (HERE / "tests").glob("*.xml")}, "suites")
    for key, label in labels.items():
        path = HERE / "tests" / (key + ".xml")
        rows = cases(path)
        if key == "dr":
            installed = cases(HERE / "installed.xml")
            check(
                sorted(rows) == sorted(load(FIX / "acceptance-dr.json")) == sorted(installed), "new tests"
            )
            check(
                len(rows) == 212 and next(iter(rows.values()))[-1] != next(iter(installed.values()))[-1],
                "installed run",
            )
            modules.update(Path(row[0]).stem for row in rows.values())
        else:
            earlier = cases(BASE / path.name)
            check(
                sorted(earlier) == sorted(rows)
                and next(iter(rows.values()))[-1] != next(iter(earlier.values()))[-1],
                key,
            )
        total[key] = len(rows)
        for file, name, seconds, stamp in rows.values():
            check(file in inputs, file)
            expected.append((label, file, name, "通过", seconds, stamp, path.relative_to(DOCS).as_posix()))
    check(Counter(expected) == Counter(map(tuple, current)), "test rows")
    check(
        Counter(tuple(row[:3]) for row in current[:2431]) == Counter(tuple(row[:3]) for row in old),
        "previous CSV",
    )
    check(len(set(row[1:3] for row in expected)) == len(expected) == 2643, "duplicate tests")
    check(dict(total) == summary["suites"] and dict(modules) == summary["modules"], "summary counts")
    check((summary["regression"], summary["new"], summary["passed"]) == (2431, 212, 2643), "totals")
    check(all(summary[k] == 0 for k in ["failures", "errors", "skipped"]), "failures")
    print("PASS 2431 + 212 cases, 22 suites and independent repeat")


def check_browser(path):
    data = load(path / "result.json")
    check(
        data["group"] == "network"
        and data["passed"]
        and data["simulated"]
        and not data["http"]
        and not data["errors"]
        and data["expected"] == [[409, "/network/actions"]],
        "network UI",
    )
    check(
        sorted(data["notes"]) == sorted(load(FIX / "net-browser.json")) and len(data["notes"]) == 58, "58"
    )
    managed = load(path / "managed.json")
    check(
        managed["simulated"]
        and sorted(managed["notes"]) == sorted(load(FIX / "dr-browser.json"))
        and len(managed["notes"]) == 19,
        "19",
    )
    for items, field, labels in [
        (data["layouts"], "p", ("board", "alerts")),
        (managed["widths"], "state", ("RUNNING", "DEGRADED")),
    ]:
        check(
            len(items) == 8
            and all(0 <= r["overflow"] <= 1 for r in items)
            and {(r[field], r["width"]) for r in items}
            == {(k, w) for k in labels for w in (1360, 768, 360, 320)},
            "screen coverage",
        )


def scenario(path):
    recovery = load(path / "recovery.json")
    calendar = load(path / "calendar.json")
    for obj in (recovery, calendar):
        check(obj["simulated"] is True and obj["production_open"] is obj["field_signed"] is False, "scope")
    check(
        recovery["snapshot"] <= recovery["interruption"] <= recovery["resumed"]
        and recovery["elapsed_s"] > 0
        and recovery["interruption"] - recovery["snapshot"] == recovery["window_s"]
        and len(set(recovery["receipts"])) == len(recovery["receipts"]) == 2
        and all(
            recovery[k] is True
            for k in ("reconciled", "primary_offline", "old_token_refused", "new_supervisor_session")
        )
        and recovery["field_target_approved"] is False,
        "recovery",
    )
    check(
        calendar["clock"] == "injected"
        and calendar["snapshots"] == 672
        and calendar["days"] == 7
        and calendar["cumulative"] == list(range(96, 673, 96))
        and calendar["failures_injected"] == calendar["recovered"] == 7
        and calendar["retained"] == 3,
        "accelerated days",
    )
    check_browser(path / "browser")


def main():
    manifest = hashes("sha256.json", HERE)
    check(
        manifest
        == {
            p.relative_to(HERE).as_posix()
            for p in HERE.rglob("*")
            if p.is_file() and p != HERE / "sha256.json" and "__pycache__" not in p.parts
        },
        "evidence coverage",
    )
    inputs = hashes("inputs.json", ROOT)
    check(
        {
            "hub-backup.cmd",
            "hub-runtime.cmd",
            "hub-windows.cmd",
            "hub-cert.cmd",
            "hub-soak.cmd",
            "hub-audit.cmd",
            "verify-dr.cmd",
            "tools/verify_dr.py",
            "tools/dr_soak.py",
            "pilot/dr_archive.py",
            "pilot/dr_archive_db.py",
            "pilot/dr_runtime.py",
            "pilot/dr_audit.py",
            "pilot/dr_cert.py",
            "pilot/dr_service_win.py",
            "pilot/dr_service.py",
            "pilot/net_hub.py",
            "pilot/net_server.py",
            "console/NetDesk.vue",
            "tests/fixtures/acceptance-dr.json",
            "tests/fixtures/dr-browser.json",
        }
        <= inputs,
        "service files",
    )
    check(
        hashes("documents.json", ROOT)
        == {
            "README.md",
            "docs/中央服务与灾难恢复.md",
            "docs/中央服务与灾难恢复验收明细.csv",
            "docs/中央服务现场复验表.csv",
            "docs/跨计算机联网与中央服务部署.md",
        },
        "guides",
    )
    summary = load(HERE / "summary.json")
    history(summary, inputs)
    for path in (HERE, HERE / "installed"):
        scenario(path)
    run = load(HERE / "soak.json")
    samples = [json.loads(s) for s in (HERE / "samples.jsonl").read_text("utf8").splitlines()]
    check(
        run["passed"] is run["simulated"] is run["ledger_verified"] is True
        and run["production_open"] is run["field_signed"] is False
        and run["elapsed_s"] >= run["duration_s"] >= 600
        and run["mode"] == "wall-clock"
        and run["pending"] == 0,
        "soak",
    )
    check(
        len(samples)
        == run["jobs"]
        == run["archived"]
        == run["receipts"]
        == len({r["receipt"] for r in samples})
        and run["automatic"] >= 2
        and run["automatic"] >= max(r["backups"] for r in samples)
        and run["peak_ms"] == max(r["latency_ms"] for r in samples)
        and run["buffered"] == sum(int(r["buffered"]) for r in samples)
        and len(run["stations"]) == 4
        and min(run["stations"].values()) > 0
        and sum(run["stations"].values()) == run["jobs"]
        and [r["job"] for r in samples] == list(range(len(samples))),
        "soak totals",
    )
    check(
        summary["soak"] == run
        and summary["recovery"] == load(HERE / "recovery.json")
        and summary["browser"] == 77,
        "summary",
    )
    check(
        summary["scm_installed"] is summary["field_signed"] is summary["production_open"] is False, "field"
    )
    field = csvrows("中央服务现场复验表.csv")[1:]
    check(len(field) == 15 and all(row[-1] == "待实测，未签认" for row in field), "field checks")
    print(
        "PASS local simulation only, field checks pending. Reconciliation, monitor, UI and timed samples verified."
    )


if __name__ == "__main__":
    main()

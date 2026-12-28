"""Compare JUnit and browser output to the exact WH1 1.2.0 acceptance inventory."""

import csv
import json
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree as ET

BASE = Path(__file__).resolve().parents[1]
MANIFEST = BASE / "tests/baseline/v1.2.0.json"
CHAIN = "browser/chain-ui/checks.json"
FAULT = "browser/chain-ui-fixture/checks.json"
EXTRA = ("warehouse", "pair", "rc", "chain", "chain_network")
COUNTS = {"warehouse": 48, "pair": 90, "rc": 243, "chain": 132, "chain_network": 1}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def read(path):
    return json.loads(path.read_bytes())


def inventory():
    doc = read(MANIFEST)
    suites = doc["suites"]
    ids = [tuple(item) for rows in suites.values() for item in rows]
    require(doc["version"] == "1.2.0" and len(suites) == 28, "Unexpected test baseline")
    require(len(ids) == len(set(ids)) == 3316, "Missing or repeated test IDs")
    for key, n in COUNTS.items():
        require(len(suites[key]) == n, f"Coverage changed in {key}")
    ui = doc["browsers"]
    require(len(ui) == 15 and sum(map(len, ui.values())) == 519, "Missing UI groups")
    require(len(ui[CHAIN]) == 63 and len(ui[FAULT]) == 66, "Chain UI baseline changed")
    for key, rows in ui.items():
        require(rows and len(rows) == len(set(rows)), f"Duplicate check in {key}")
    return doc


def same(expected, actual, name):
    expected, actual = Counter(expected), Counter(actual)
    if expected != actual:
        missing, added = list(expected - actual)[:2], list(actual - expected)[:2]
        raise ValueError(f"{name} missing={missing} unexpected={added}")


def junit(path, expected):
    xml = ET.parse(path)
    suites = list(xml.iter("testsuite"))
    require(len(suites) == 1, f"{path.name} requires one suite")
    suite = suites[0]
    require(all(int(suite.attrib[k]) == 0 for k in ("errors", "failures", "skipped")), path.name)
    require(not any(node.tag in {"failure", "error", "skipped"} for node in xml.iter()), path.name)
    require(int(suite.attrib["tests"]) == len(expected), f"Count changed in {path.name}")
    cases = list(suite.iter("testcase"))
    same(map(tuple, expected), ((t.attrib["classname"], t.attrib["name"]) for t in cases), path.name)
    return len(cases)


def browser(path, key, expected):
    obj = read(path)
    require(obj.get("simulated") is True, f"Missing simulation flag {key}")
    if key != "network/browser/managed.json":
        require(obj.get("passed") is True, f"Browser failed {key}")
    require(not obj.get("errors") and not obj.get("http"), f"Browser errors {key}")
    same(expected, obj["notes"], key)
    if key in (CHAIN, FAULT):
        backend = "local-server" if key == CHAIN else "browser-fixture"
        require(obj["backend"] == backend and obj["group"] == path.parent.name, f"Wrong backend {key}")
        wanted = [
            (s, w) for s in ("ship-review", "return-review", "central") for w in (1360, 1024, 768, 360, 320)
        ]
        same(wanted, ((item["name"], item["width"]) for item in obj["layouts"]), key)
        require(all(0 <= row["overflow"] <= 1 for row in obj["layouts"]), f"Layout overflow {key}")
    return len(expected)


def receipt(path):
    report = read(path)
    require(
        report["verified"] is True
        and report["hardware"] == "SIMULATED"
        and report["transport"] == "TLS-loopback",
        "Unexpected receipt source",
    )
    rows = report["rows"]
    same(["ST-03", "RC-02"], (row["station"] for row in rows), "Two stations")
    for field, size in (("parcel", 1), ("attempt", 2), ("receipt", 2)):
        require(all(row[field] for row in rows) and len({row[field] for row in rows}) == size, field)
    for row in rows:
        n = 13 if row["station"] == "ST-03" else 26
        require(row["matched_files"] == n and row["central_files"] == n + 1, "Missing file")
        require(row["offline"] == "NET_OFFLINE", "Offline step missing")
        require(row["net_g"] == 1800, "Different reference weight")
    return sum(row["matched_files"] for row in rows)


def report(root, suites, ui, backend="source"):
    ref = inventory()
    results = {}
    groups = {}
    for name in suites:
        results[name] = junit(root / name / (name + ".xml"), ref["suites"][name])
    for key in ui:
        groups[key] = browser(root / key, key, ref["browsers"][key])
    complete = set(suites) == set(ref["suites"]) and set(ui) == set(ref["browsers"])
    result = {
        "baseline": ref["version"],
        "simulated": True,
        "field_signed": False,
        "production_open": False,
        "complete": complete,
        "suites": results,
        "tests": sum(results.values()),
        "browsers": groups,
        "previous_ui": sum(n for key, n in groups.items() if key not in (CHAIN, FAULT)),
        "chain_backend": backend if CHAIN in groups else None,
        "chain_ui": groups.get(CHAIN, 0),
        "mock_ui": groups.get(FAULT, 0),
    }
    if "chain_network" in suites:
        result["matched_files"] = receipt(root / "chain_network/receipt.json")
    if not complete and "network/browser/managed.json" in groups:
        from tools import verify_dr

        verify_dr.ui(root / "network")
    if complete:
        from tools import verify_warehouse

        verify_warehouse.verify(root, True)
    return result


def publish(root, result):
    out = root / "summary"
    out.mkdir(exist_ok=False)
    ref = inventory()
    with (out / "checks.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["channel", "suite", "check", "status"])
        for group in result["suites"]:
            for mod, name in ref["suites"][group]:
                writer.writerow(["pytest", group, mod + "::" + name, "PASS"])
        for group in result["browsers"]:
            for name in ref["browsers"][group]:
                writer.writerow(["browser", group, name, "PASS"])
    (out / "result.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")

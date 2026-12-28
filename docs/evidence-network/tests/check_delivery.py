"""Audit WH1 network delivery offline. Uses only Python 3.12 standard library modules."""

import csv
import hashlib
import json
import math
import re
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[3]
DOCS = ROOT / "docs"
BASE = DOCS / "evidence-fleet"
HERE = DOCS / "evidence-network"
FIXTURES = ROOT / "tests/fixtures"
REGRESSION = 2218
HEADER = ["阶段", "测试源码", "用例名称", "结果", "耗时（秒）", "批次开始时间", "证据路径"]
BROWSERS = {"network": 58, "fleet": 63, "manage": 12, "layout": 25, "floor": 11, "identity": 129}
GUIDES = {
    "README.md",
    "docs/跨计算机联网与中央服务部署.md",
    "docs/联网现场复验记录表.csv",
    "docs/联网与中央服务验收明细.csv",
}
REQUIRED_INPUTS = {
    ".github/workflows/acceptance.yml",
    "central-service.cmd",
    "station-node.cmd",
    "verify-network.cmd",
    "tools/verify_network.py",
    "tools/verify_fleet.py",
    "pilot/__main__.py",
    "pilot/identity.py",
    "pilot/net_wire.py",
    "pilot/net_hub.py",
    "pilot/net_sample.py",
    "pilot/net_media.py",
    "pilot/net_node.py",
    "pilot/net_store.py",
    "pilot/net_server.py",
    "console/NetDesk.vue",
    "console/ManageDesk.vue",
    "console/net.ts",
    "console/net.css",
    "tests/hub_process.py",
    "tests/net_flow.py",
    "tests/net-ui.cjs",
    "tests/fixtures/acceptance-network.json",
    "tests/fixtures/net-browser.json",
    "tests/fixtures/fleet-browser.json",
}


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


def integer(n, lo=1, hi=2**53 - 1):
    return type(n) is int and lo <= n <= hi


def hex_value(s, size):
    return isinstance(s, str) and len(s) == size and re.fullmatch("[0-9a-f]+", s)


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
    previous = read_csv("多工位协同与集中监控验收明细.csv")
    current = read_csv("联网与中央服务验收明细.csv")
    added = names("acceptance-network.json")
    total = REGRESSION + len(added)
    check(len(previous) == REGRESSION and len(current) == total, "CSV totals")
    check(
        Counter(row[:3] for row in previous) == Counter(row[:3] for row in current[:REGRESSION]),
        "Previous CSV scope changed",
    )
    baseline = {path.stem: path for path in (BASE / "tests").glob("*.xml")}
    labels = {Path(row[6]).stem: row[0] for row in previous}
    check(len(baseline) == 20 and set(labels) == set(baseline), "Previous suite list")
    labels["network"] = current[REGRESSION][0]
    files = {path.stem: path for path in (HERE / "tests").glob("*.xml")}
    check(set(files) == set(labels) and len(files) == 21, "Delivered suite list")
    expected = []
    counts = {}
    for name, path in files.items():
        stamp, cases, keys = junit(path)
        if name in baseline:
            check(junit(baseline[name])[2] == keys, "Previous case mismatch: " + name)
        else:
            check(sorted(k.replace(".", "/") + ".py::" + n for k, n in keys) == added, "New case inventory")
            check(all(module.startswith("tests.net_") for module, _ in keys), "Network test modules")
            installed_at, _, installed_keys = junit(HERE / "installed-network.xml")
            check(installed_keys == keys and installed_at != stamp, "Independent network run")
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
        summary["suites"] == counts and all(integer(n) for n in summary["suites"].values()), "Suite totals"
    )
    for key, value in (("regression", REGRESSION), ("added", len(added)), ("passed", total)):
        check(integer(summary[key]) and summary[key] == value, "Summary count: " + key)
    print("PASS", REGRESSION, "+", len(added), "cases in", len(files), "suites")


def browser(summary):
    check(
        summary["browser"] == BROWSERS and all(integer(n) for n in summary["browser"].values()),
        "Browser counts",
    )
    for group, count in BROWSERS.items():
        locations = [HERE / f"{group}-browser.json"]
        if group == "network":
            locations = [HERE / "browser/result.json", HERE / "installed-browser.json"]
        if group in ("network", "fleet"):
            notes = names("net-browser.json" if group == "network" else "fleet-browser.json")
            conflicts = [[409, f"/{group}/actions"]]
            screens = Counter(
                (None, page, width) for page in ("board", "alerts") for width in (1360, 768, 360, 320)
            )
        else:
            previous = load(
                (DOCS / "evidence-live" if group == "identity" else BASE) / f"{group}-browser.json"
            )
            notes = sorted(previous["notes"])
            conflicts = []
            screens = Counter((r.get("d"), r["p"], r["width"]) for r in previous["layouts"])
        check(len(notes) == len(set(notes)) == count, "Browser scope: " + group)
        for path in locations:
            data = load(path)
            check(
                data["group"] == group
                and data["passed"] is data["simulated"] is True
                and sorted(data["notes"]) == notes
                and data.get("expected", []) == conflicts
                and data["errors"] == data["http"] == [],
                "Browser: " + str(path),
            )
            layouts = data["layouts"]
            check(
                Counter((r.get("d"), r["p"], r["width"]) for r in layouts) == screens
                and all(type(r["overflow"]) in (int, float) and 0 <= r["overflow"] <= 1 for r in layouts),
                "Browser layouts: " + str(path),
            )
    for panel in ("board", "alerts"):
        for width in (1360, 360):
            shot = HERE / "browser" / f"{panel}-{width}.png"
            check(shot.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"), "Screenshot: " + shot.name)
    print("PASS browser", BROWSERS, "and independent installation")


def exchange(data):
    check(
        data["simulated"] is data["tls"] is data["alarm_closed"] is True
        and data["production_open"] is data["field_signed"] is False
        and data["stations"] == ["ST-03", "ST-04", "RC-02", "RC-03"]
        and data["revoked"] == "RC-03"
        and integer(data["offline_buffered"], 2, 2)
        and integer(data["central_restart_pending"], 1, 1),
        "WH1 station scope, offline queue, restart and revocation",
    )
    jobs = data["jobs"]
    proofs = data["verified"]
    expected = {"SIM-NET-001": "ST-03", "SIM-RETURN-002": "RC-02", "SIM-TRANSFER-003": "ST-04"}
    check(
        len(jobs) == len(proofs) == len(expected)
        and len({j["id"] for j in jobs}) == len({j["receipt"] for j in jobs}) == len(jobs)
        and {j["parcel"]: j["station"] for j in jobs} == expected
        and {p["parcel"]: p["station"] for p in proofs} == expected
        and all(
            j["stage"] == "DONE"
            and integer(j["at"])
            and hex_value(j["id"], 32)
            and hex_value(j["receipt"], 32)
            for j in jobs
        ),
        "Wrong or duplicate job, parcel or receipt",
    )
    by_parcel = {j["parcel"]: j for j in jobs}
    for proof in proofs:
        job = by_parcel[proof["parcel"]]
        check(
            proof["verified"] is proof["simulated"] is True
            and proof["production_open"] is False
            and proof["warehouse"] == "WH1"
            and proof["receipt"] == job["receipt"]
            and integer(proof["at"])
            and integer(proof["received"])
            and proof["at"] <= proof["received"] + 90
            and proof["received"] == job["at"]
            and integer(proof["weight_g"], 1, 100000)
            and integer(proof["frames"], 1, 10000000)
            and hex_value(proof["sha256"], 64),
            "Receipt mismatch: " + job["parcel"],
        )
        media = proof["media"]
        check(
            set(media) == {"top", "side"}
            and all(
                set(stream) == {"sha256", "bytes"}
                and hex_value(stream["sha256"], 64)
                and integer(stream["bytes"])
                for stream in media.values()
            )
            and media["top"]["sha256"] != media["side"]["sha256"],
            "Two simulated camera records required for " + job["parcel"],
        )
        for camera, stream in media.items():
            clip = HERE / "samples" / proof["station"] / (camera + ".mp4")
            check(
                clip.stat().st_size == stream["bytes"]
                and hashlib.sha256(clip.read_bytes()).hexdigest() == stream["sha256"],
                "Sample mismatch: " + proof["station"] + " " + camera,
            )
    print("PASS WH1 four-node TLS exchange, three verified simulated receipts and two streams per job")


def main():
    manifest = hashes("sha256", HERE)
    files = {
        p.relative_to(HERE).as_posix()
        for p in HERE.rglob("*")
        if p.is_file() and p != HERE / "sha256.json" and "__pycache__" not in p.parts and p.suffix != ".pyc"
    }
    check(files == manifest, "Unlisted evidence")
    inputs = hashes("inputs", ROOT)
    check(REQUIRED_INPUTS <= inputs, "Missing station or central service inputs")
    check(hashes("documents", ROOT) == GUIDES, "Delivery guides")
    summary = load(HERE / "summary.json")
    check(
        summary["simulated"] is True
        and summary["field_signed"] is False
        and summary["production_open"] is False
        and all(integer(summary[k], 0, 0) for k in ("failures", "errors", "skipped")),
        "Summary",
    )
    inventories(summary, inputs)
    with (DOCS / "联网现场复验记录表.csv").open(encoding="utf-8-sig", newline="") as fp:
        field = list(csv.DictReader(fp))
    check(
        [r["编号"] for r in field] == [f"N{n:02d}" for n in range(1, 18)]
        and all(r["结论"] == "待实测，未签认" and not r["实测结果"] for r in field),
        "Field checklist scope or status",
    )
    required = {
        "PASS offline preparation",
        "PASS new environment",
        "PASS second launch",
        "PASS installed hub and station launchers",
        "PASS deliberate heartbeat timeout, supervisor alert closure and pickup",
        "PASS launchers after final transport checks",
        "PASS independent network",
        "PASS independent UI",
    }
    check(
        summary["installation_checked"] is True
        and required <= set((HERE / "installation.txt").read_text("utf-8-sig").splitlines()),
        "Independent installation check",
    )
    browser(summary)
    exchange(load(HERE / "exchange.json"))


if __name__ == "__main__":
    main()

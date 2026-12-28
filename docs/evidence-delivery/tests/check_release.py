"""Offline cross-check of case names, reports, release manifest and optional installer."""

import csv
import json
from collections import Counter
from hashlib import file_digest
from pathlib import Path
from xml.etree import ElementTree as ET

HERE = Path(__file__).resolve().parents[1]
DOC = HERE.parent
ROOT = DOC.parent
EXE = "ShipPilot-1.1.0-x64.exe"


def require(ok, label):
    if not ok:
        raise RuntimeError("Invalid evidence: " + str(label))


def load(file):
    return json.loads(file.read_bytes())


def sha(file):
    with file.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def rows(file):
    with file.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.reader(stream))[1:]


def cases(path):
    doc = ET.parse(path)
    (suite,) = doc.iter("testsuite")
    records = list(suite.iter("testcase"))
    require(len(records) == int(suite.attrib["tests"]) > 0, path)
    require(not any(int(suite.attrib[k]) for k in ["errors", "failures", "skipped"]), path)
    require(not any(t.tag in {"error", "failure", "skipped"} for t in doc.iter()), path)
    stamp = suite.attrib["timestamp"]
    result = {}
    for r in records:
        file = r.attrib["classname"].replace(".", "/") + ".py"
        case = r.attrib["name"]
        key = file + "::" + case
        require(key not in result and (ROOT / file).is_file() and float(r.attrib["time"]) >= 0, key)
        result[key] = [file, case, "通过", r.attrib["time"], stamp, path.relative_to(DOC).as_posix()]
    return result, stamp


def run():
    summary = load(HERE / "summary.json")
    require(
        summary["production_open"] is summary["field_signed"] is False and summary["simulated"] is True,
        "scope",
    )
    hashes = load(HERE / "sha256.json")
    for key, h in hashes.items():
        file = (ROOT / key).resolve()
        require(file.is_relative_to(ROOT) and file.is_file() and sha(file) == h, key)
    old = rows(DOC / "中央服务与灾难恢复验收明细.csv")
    labels = {Path(r[-1]).stem: r[0] for r in old}
    require(len(labels) == 22 and len(old) == 2643, "baseline")
    labels["delivery"] = "安装部署与现场交接"
    entries = []
    all_names = set()
    counts = {}
    require({p.stem for p in (HERE / "tests").glob("*.xml")} == set(labels), "suites")
    for name, label in labels.items():
        actual, stamp = cases(HERE / "tests" / (name + ".xml"))
        if name != "delivery":
            prior, first = cases(DOC / "evidence-dr/tests" / (name + ".xml"))
            require(first != stamp and actual.keys() == prior.keys(), name)
        else:
            require(sorted(actual) == sorted(load(ROOT / "tests/acceptance-delivery.json")), "new")
            require(
                Counter(r[0] for r in actual.values())
                == {
                    "tests/delivery_ops_field.py": 48,
                    "tests/delivery_setup.py": 77,
                    "tests/delivery_wizard.py": 34,
                },
                "groups",
            )
        require(not all_names.intersection(actual), name)
        all_names.update(actual)
        entries.extend([[label, *v] for v in actual.values()])
        counts[name] = len(actual)
    require(
        entries == rows(DOC / "安装部署验收明细.csv")
        and len(entries) == 2802
        and counts == summary["suites"],
        "csv",
    )
    require(
        [summary[k] for k in ["passed", "regression", "new", "errors", "failures", "skipped", "browser"]]
        == [2802, 2643, 159, 0, 0, 0, 77],
        "totals",
    )
    print("PASS 2643 + 159 = 2802 unique tests in 23 suites")
    for name, baseline, n in (("managed", "dr-browser", 19), ("result", "net-browser", 58)):
        results = load(HERE / "browser" / (name + ".json"))
        require(
            len(results["notes"]) == n
            and sorted(results["notes"]) == sorted(load(ROOT / "tests/fixtures" / (baseline + ".json"))),
            name,
        )
    require(
        len(rows(DOC / "安装部署现场复验表.csv")) == 21
        and all(r[-1] == "待实测，未签认" for r in rows(DOC / "安装部署现场复验表.csv")),
        "field",
    )
    fresh = load(HERE / "new.json")
    upgrade = load(HERE / "upgrade.json")
    for test in (fresh, upgrade):
        require(
            test["sha256"] == summary["installer"]["sha256"]
            and test["version"] == "1.1.0"
            and test["simulated"]
            and not test["production_open"]
            and not test["field_signed"],
            "exe",
        )
        for step in test["steps"]:
            if "code" in step:
                require(
                    step["code"]
                    == (
                        2 if step["case"] in {"no-rollback", "changed-program", "changed-signature"} else 0
                    ),
                    step,
                )
    require(
        [t["case"] for t in fresh["steps"]]
        == "clean-install wizard environment desk startup persistent-profile repeat-install still-configured no-rollback changed-program changed-signature verified-again".split(),
        "new",
    )
    seq = {t["case"]: t for t in upgrade["steps"]}
    require(
        list(seq)
        == "base enroll sealed-offline upgrade snapshot new-profile new-client-sync offline-reviewed rollback old-client-sync resumed".split(),
        "upgrade",
    )
    require(
        seq["sealed-offline"]["pending"] == seq["snapshot"]["pending"] == 2
        and seq["offline-reviewed"]["cleared"]
        and seq["resumed"]["retained_new"]
        and seq["resumed"]["pending"] == 0
        and seq["resumed"]["receipts"] == 2,
        "queue",
    )
    store = load(HERE / "store.json")
    require(
        store["starts"] == 2
        and store["retained"]
        and store["verified_files"] == 1731
        and not any(c["status"] == "FAIL" for c in store["checks"]),
        "postgres",
    )
    listing = (HERE / "release.lst").read_text("utf8").splitlines()
    require(listing[0] == "1.1.0 WH1-queue-1" and len(listing) - 1 == 9337, "inventory")
    for row in listing[1:]:
        h, rel = row.split(" ", 1)
        if rel.split("/")[0] not in ("runtime", "licenses", "node_modules"):
            require(sha(ROOT / rel) == h, rel)
    print(
        "PASS 77 UI checks, offline EXE, upgrade, rollback, database, field boundaries and",
        len(hashes),
        "files",
    )
    exe = ROOT.parent / EXE
    if exe.is_file():
        require(
            sha(exe) == summary["installer"]["sha256"]
            and exe.stat().st_size == summary["installer"]["bytes"],
            EXE,
        )
        print("PASS", EXE)
    else:
        print("EXE stored separately. Place it beside the source directory to verify its digest.")


if __name__ == "__main__":
    run()

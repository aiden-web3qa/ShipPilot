"""Local and CI acceptance use the same sequence of checks."""

import argparse
import os
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ui", action="store_true")
    parser.add_argument("--media", action="store_true")
    parser.add_argument("--delivery", action="store_true")
    parser.add_argument("--trace", action="store_true")
    parser.add_argument("--reports", type=Path, default=Path("artifacts"))
    opt = parser.parse_args()
    report = opt.reports.resolve()
    report.mkdir(exist_ok=True, parents=True)
    workflow = report / "workflow"
    workflow.mkdir(exist_ok=True)
    (workflow / "requests.jsonl").write_text("", "utf8")
    os.environ["P1_REPORT_24"] = str(workflow)
    os.environ["P1_REPORT_30"] = str(report / "phase30")
    py = sys.executable
    os.environ["PYTHONUTF8"] = "1"
    if opt.ui and not os.environ.get("NODE_PATH"):
        siblings = Path(sys.base_prefix).parent / "node/node_modules"
        if (siblings / "playwright/package.json").exists():
            os.environ["NODE_PATH"] = str(siblings)

    def run(*cmd):
        print(">", Path(cmd[0]).name, *cmd[1:], flush=True)
        subprocess.run(cmd, check=True)

    folders = ["core", "edge", "lab", "adapters", "worker", "tools", "gateway", "templates", "ops"]
    run(py, "-m", "ruff", "format", "--check", *folders, "tests")
    run(py, "-m", "ruff", "check", *folders, "tests")
    run(py, "-m", "mypy", *folders)
    run(py, "tests/fixtures/12_check_contract.py")
    run(py, "tests/fixtures/edge_smoke.py")
    run(shutil.which("npm.cmd" if os.name == "nt" else "npm") or "npm", "run", "build")
    file = report / "junit.xml"
    run(py, "-m", "pytest", "--tb=short", "-q", "--junitxml=" + str(file))
    tests = list(ElementTree.parse(file).iter("testcase"))
    import json

    inventory = json.loads(Path("tests/fixtures/acceptance-v30.json").read_text("utf8"))
    names = [t.attrib["name"] for t in tests]
    missing = sorted(set(inventory) - set(names))
    if not inventory or missing or any(t.find("skipped") is not None for t in tests):
        raise RuntimeError(f"Skipped or missing mandatory tests: {missing}")
    print("PASS required case inventory", len(inventory), flush=True)
    counts = Counter(t.attrib["name"][5:8] for t in tests)
    print("PASS", sorted(counts.items()), flush=True)
    if opt.ui:
        os.environ["P1_SHOTS"] = str(report)
        run(py, "-m", "lab", "--ui-test")
    if opt.trace:
        run(py, "-m", "tools.trace_report", "--dest", str(report / "trace"))
    if opt.delivery:
        run(py, "-m", "tools.delivery_report", "--dest", str(report / "delivery"))
    if opt.media:
        run(py, "-m", "tools.media_trials", "--dest", str(report / "media"))
    print(
        "验收运行结束。浏览器步骤" + ("已执行" if opt.ui else "未选择，追加 --ui 可运行") + "。", flush=True
    )


if __name__ == "__main__":
    main()

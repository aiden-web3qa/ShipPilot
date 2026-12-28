"""Run the 1.7 recognition checks without changing the historical acceptance inventory."""

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.baseline_report import BASE, junit, read, require, same
from tools.verify_baseline import external_temp, run, settings

MANIFEST = BASE / "tests/baseline/v1.7.0.json"


def check(xml, browser):
    expected = read(MANIFEST)
    require(expected["version"] == "1.7.0", "Recognition baseline changed")
    require(len(expected["tests"]) == len(set(map(tuple, expected["tests"]))) > 0, "Invalid tests")
    require(len(expected["browser"]) == len(set(expected["browser"])) > 0, "Invalid UI checks")
    require((len(expected["tests"]), len(expected["browser"])) == (104, 53), "Incomplete AI verification")
    count = junit(xml, expected["tests"])
    ui = read(browser)
    require(
        ui["passed"] is True
        and ui["provider"] == "stub"
        and ui["simulated"] is True
        and ui["http"] == ui["errors"] == [],
        "Recognition browser failure",
    )
    same(expected["browser"], ui["notes"], "Recognition UI")
    same(
        [(view, width) for view in ("manage", "ops") for width in (320, 360, 768, 1024, 1360)],
        [(row["name"], row["width"]) for row in ui["layouts"]],
        "Recognition layouts",
    )
    require(all(0 <= row["overflow"] <= 1 for row in ui["layouts"]), "Recognition horizontal overflow")
    return dict(
        version="1.7.0",
        source="Windows loopback",
        simulated=True,
        provider="stub",
        field_signed=False,
        production_open=False,
        tests=count,
        browser=len(ui["notes"]),
        layouts=len(ui["layouts"]),
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--reports", type=Path)
    args = p.parse_args()
    stamp = datetime.now(timezone.utc).strftime("recognition-%Y%m%d-%H%M%S-%f")
    out = (args.reports or Path("artifacts") / stamp).resolve()
    require(Path.cwd().resolve() == BASE, "Run from the repository root")
    out.mkdir(exist_ok=False, parents=True)
    root = Path(os.environ["LOCALAPPDATA"]) / "Temp"
    if os.environ.get("GITHUB_ACTIONS") == "true":
        root = Path(os.environ["RUNNER_TEMP"])
    root.mkdir(parents=True, exist_ok=True)
    env = settings()
    xml = out / "recognition.xml"
    ui = out / "browser"
    py = [sys.executable, "-B", "-u", "-m"]
    with TemporaryDirectory(dir=root, prefix="wh1-") as folder:
        scratch = Path(folder)
        env.update(external_temp(scratch))
        run(
            out,
            "recognition",
            [
                *py,
                "pytest",
                "-q",
                "--tb=short",
                "-W",
                "error",
                "tests/recognition_flow.py",
                "--basetemp=" + str(scratch / "tests"),
                "--junitxml=" + str(xml),
            ],
            env,
        )
        run(out, "recognition-offline", [*py, "tools.astra_accept"], env)
        run(out, "recognition-ui", [*py, "tools.hosting_walk", str(ui), "--quality"], env)
    verified = check(xml, ui / "checks.json")
    (out / "result.json").write_text(json.dumps(verified, indent=2) + "\n", "utf8")
    print(json.dumps(verified), flush=True)


if __name__ == "__main__":
    main()

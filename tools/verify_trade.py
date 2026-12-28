"""Run the 1.3 order-center checks without changing the historical acceptance inventory."""

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.baseline_report import BASE, junit, read, require, same
from tools.verify_baseline import external_temp, run, settings

MANIFEST = BASE / "tests/baseline/v1.3.0.json"


def check(xml, browser, measurements):
    expected = read(MANIFEST)
    count = junit(xml, expected["tests"])
    ui = read(browser)
    sample = read(measurements)
    require(
        ui["passed"] is True and ui["simulated"] is True and ui["http"] == ui["errors"] == [],
        "Order center browser failure",
    )
    same(expected["browser"], ui["notes"], "Order center UI")
    same(
        [
            (view, width)
            for view in ("start", "short", "basket", "intake")
            for width in (320, 360, 768, 1024, 1360)
        ],
        [(row["name"], row["width"]) for row in ui["layouts"]],
        "Order center layouts",
    )
    require(all(0 <= row["overflow"] <= 1 for row in ui["layouts"]), "Order center horizontal overflow")
    for key, n in dict(
        orders=100000, claims=10000, stores=5, staff=30, buyers=30000, days=180, skus=200
    ).items():
        require(sample[key] == n, key)
    require(sample["simulated"] is True and len(sample["search_ms"]) == 4, "Missing test metrics")
    return dict(
        version="1.3.0",
        source="Windows loopback",
        simulated=True,
        field_signed=False,
        production_open=False,
        tests=count,
        browser=len(ui["notes"]),
        layouts=len(ui["layouts"]),
        metrics={
            k: sample[k]
            for k in (
                "orders",
                "claims",
                "stores",
                "staff",
                "buyers",
                "days",
                "skus",
                "batches",
                "seconds",
                "search_ms",
            )
        },
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--reports", type=Path)
    args = p.parse_args()
    stamp = datetime.now(timezone.utc).strftime("orders-%Y%m%d-%H%M%S-%f")
    out = (args.reports or Path("artifacts") / stamp).resolve()
    require(Path.cwd().resolve() == BASE, "Run from the repository root")
    out.mkdir(exist_ok=False, parents=True)
    root = Path(os.environ["LOCALAPPDATA"]) / "Temp"
    if os.environ.get("GITHUB_ACTIONS") == "true":
        root = Path(os.environ["RUNNER_TEMP"])
    root.mkdir(parents=True, exist_ok=True)
    env = settings()
    xml = out / "trade.xml"
    measurements = out / "metrics.json"
    ui = out / "browser"
    py = [sys.executable, "-B", "-u", "-m"]
    with TemporaryDirectory(dir=root, prefix="wh1-") as folder:
        scratch = Path(folder)
        env.update(external_temp(scratch))
        run(
            out,
            "trade",
            [
                *py,
                "pytest",
                "-q",
                "--tb=short",
                "-W",
                "error",
                "tests/trade_center.py",
                "--basetemp=" + str(scratch / "tests"),
                "--junitxml=" + str(xml),
            ],
            dict(env, TRADE_METRICS=str(measurements)),
        )
        run(out, "trade-ui", [*py, "tools.trade_walk", str(ui)], env)
    verified = check(xml, ui / "checks.json", measurements)
    (out / "result.json").write_text(json.dumps(verified, indent=2) + "\n", "utf8")
    print(json.dumps(verified), flush=True)


if __name__ == "__main__":
    main()

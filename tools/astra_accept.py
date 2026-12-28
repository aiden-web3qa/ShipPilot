"""Default is local and consumes no credits. Only a host administrator can opt in to real requests."""

import argparse
import json
import os
from pathlib import Path

from core.common import Problem, decode
from pilot import advice_model as model
from pilot.hosted import credentials, Site
from pilot.hosting_cost import Ledger
from pilot.recognition import evaluate, metrics, pictures, latest


def main():
    p = argparse.ArgumentParser(description=__doc__)
    opts = p.add_mutually_exclusive_group()
    opts.add_argument("--live", action="store_true")
    opts.add_argument("--report", action="store_true")
    p.add_argument("--run")
    p.add_argument("--calls", choices=range(1, 7), type=int)
    args = p.parse_args()
    if args.live != bool(args.run and args.calls) or (not args.live and (args.run or args.calls)):
        p.error("Explicit --live --run NAME --calls N required")
    if not (args.live or args.report):
        data = pictures()
        batches = {
            n: dict(
                model.simulate(data[4 * n : 4 * n + 4]), issue=None, usage=None, ms=0, effort_echoed=False
            )
            for n in range(6)
        }
        print(json.dumps(dict(status="OFFLINE", provider="simulator-1", calls=0, **metrics(batches))))
        return
    os.umask(0o077)
    base = Path("/var/lib/shippilot")
    cfg = Path("/etc/shippilot")
    site = Site(decode((cfg / "site.json").read_bytes()), "1" * 64)
    ledger = Ledger(base, site.tariff, recover=False)
    if args.live:
        model._CREDENTIALS = credentials(Path(os.environ.get("CREDENTIALS_DIRECTORY", str(cfg))))
        os.environ["SHIP_AI_CLOUD"] = "1"
        os.environ["SHIP_AI_DAILY"] = str(site.daily)
        info = evaluate(ledger, args.run, args.calls)
    else:
        info = latest(ledger)
    print(
        json.dumps(
            dict(
                quality=info,
                monthly=ledger.summary(),
                model=model.MODEL,
                effort=model.EFFORT,
                simulated_inputs=True,
                hardware=False,
                field_signed=False,
            )
        )
    )
    if info["status"] != "PASS":
        raise SystemExit(2)


if __name__ == "__main__":
    try:
        main()
    except Problem as error:
        raise SystemExit(error.code) from None
    except (ValueError, OSError):
        raise SystemExit("QA_CHECK_CONFIG_OR_RUN_ID") from None

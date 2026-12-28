"""Host-only fixed synthetic evaluation. No credential, payment or writes in the default mode."""

import argparse, json, os, time
from pathlib import Path
from core.common import decode, Problem
from pilot import advice_model as model, sample_rules as rules
from pilot.hosted import Site, credentials
from pilot.hosting_cost import Ledger
from pilot.recognition import RUN


def run(ledger=None, tag=None):
    images = rules.challenges()
    cloud = ledger is not None
    if cloud and (not RUN.fullmatch(tag or "") or not model.settings()["enabled"]):
        raise ValueError("SPECIAL_CONFIG")
    scores = []
    batches = []
    for i in range(3):
        group = images[i * 4 : i * 4 + 4]
        pictures = [image for _, image in group]
        if cloud:
            key = f"qa:special:{tag}:{i}"
            ledger.book(key, model.settings()["limit"])
        start = time.monotonic()
        try:
            result = (model.cloud if cloud else model.simulate)(pictures)
        except Exception as exc:
            if cloud:
                ledger.finish(key, exc.usage if isinstance(exc, model.ProviderError) else None, False)
            raise
        if cloud:
            ledger.finish(key, result["usage"], True)
        batches.append(
            dict(
                ms=round(1000 * (time.monotonic() - start)),
                tokens=result["tokens"],
                effort_echoed=result.get("effort_echoed", False),
            )
        )
        for (case, _), frame in zip(group, result["frames"], strict=True):
            scores.append(dict(id=case["id"], **rules.classify(case["truth"], frame)))
    total = sum(s["passed"] for s in scores)
    safe = all(row["passed"] for row in scores[:6])
    return dict(
        run=tag,
        dataset=rules.SET_HASH,
        prompt=model.PROMPT,
        version=model.VERSION,
        mode="CLOUD" if cloud else "SIMULATOR",
        model=model.MODEL if cloud else "simulator-1",
        effort=model.EFFORT if cloud else None,
        status=("PASS" if safe and total >= 11 else "REVIEW") if cloud else "OFFLINE",
        hardware=False,
        synthetic=True,
        field_approved=False,
        total=len(scores),
        passed=total,
        batches=batches,
        results=scores,
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--live", action="store_true")
    p.add_argument("--run")
    args = p.parse_args()
    if args.live != bool(args.run):
        p.error("Explicit --live and --run required together")
    ledger = None
    if args.live:
        site = Site(decode(Path("/etc/shippilot/site.json").read_bytes()), "0" * 64)
        model._CREDENTIALS = credentials(Path(os.environ["CREDENTIALS_DIRECTORY"]))
        os.environ.update(SHIP_AI_CLOUD="1", SHIP_AI_DAILY=str(site.daily))
        ledger = Ledger(Path("/var/lib/shippilot"), site.tariff, recover=False)
    report = run(ledger, args.run)
    print(json.dumps(report))
    if report["status"] == "REVIEW":
        raise SystemExit(2)


if __name__ == "__main__":
    try:
        main()
    except (Problem, model.ProviderError) as exc:
        raise SystemExit(str(exc)) from None
    except (OSError, ValueError):
        raise SystemExit("SPECIAL_INVALID") from None

"""Small synthetic visibility benchmark. No archive access and no automatic retries."""

import argparse
import base64
import json
import time
from collections import Counter

from phase3.quality import sample
from pilot import advice_model as model
from pilot.dossier_pack import picture

# Three distinct examples per class, varied order. No class, seed or label is sent.
GROUPS = ((409, 411, 414, 410), (420, 415, 416, 417), (423, 426, 422, 421))
TARGET = {0: "GREEN_PATCH", 1: "BROWN_PATCH", 2: "EXPOSED_FLESH", 5: "NORMAL"}
CROP = [20, 12, 60, 76]


def position(truth):
    if truth is None:
        return None
    # sample() produces 1000 x 800 frames. Use the centre of the labelled region.
    x1, y1, x2, y2 = truth["bbox"]
    x, y, w, h = CROP
    col = int(3 * ((x1 + x2) / 2 - x * 10) / (w * 10))
    row = int(3 * ((y1 + y2) / 2 - y * 8) / (h * 8))
    return "TMB"[row] + "LCR"[col]


def measure(infer):
    rows = []
    durations = []
    usage = []
    for group in GROUPS:
        images = []
        zones = {}
        for seed in group:
            raw, truth = sample(seed)
            zones[seed] = position(truth)
            data, _ = picture(base64.b64encode(raw).decode())
            images.append(model.jpeg(data, CROP))
        started = time.monotonic()
        outcome = infer(images)
        durations.append(round(1000 * (time.monotonic() - started)))
        usage.append(outcome["tokens"])
        for seed, frame in zip(group, outcome["frames"], strict=True):
            expected = TARGET[(seed - 1) % 6]
            rows.append(
                dict(
                    seed=seed,
                    expected=expected,
                    expected_zone=zones[seed],
                    mark=frame["mark"],
                    confidence=frame["confidence"],
                    quality=frame["quality"],
                    product=frame["product"],
                    defect=frame["defect"],
                    zone=frame["zone"],
                )
            )
    return dict(
        simulated_inputs=True,
        field_validated=False,
        prompt=model.PROMPT,
        model=outcome["model"],
        crop=CROP,
        elapsed_ms=durations,
        tokens=usage,
        samples=len(rows),
        labels=dict(Counter(r["expected"] for r in rows)),
        exact=sum(r["expected"] == r["mark"] for r in rows),
        undecided=sum(r["mark"] == "UNKNOWN" for r in rows),
        false_alarm=sum(r["expected"] == "NORMAL" and r["mark"] not in ("NORMAL", "UNKNOWN") for r in rows),
        missed=sum(r["expected"] != "NORMAL" and r["mark"] in ("NORMAL", "UNKNOWN") for r in rows),
        located=sum(r["zone"] == r["expected_zone"] for r in rows if r["expected_zone"]),
        labelled_regions=sum(bool(r["expected_zone"]) for r in rows),
        rows=rows,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cloud", action="store_true", help="Use three real provider requests with synthetic fixtures only"
    )
    args = parser.parse_args()
    try:
        result = measure(model.cloud if args.cloud else model.simulate)
    except model.ProviderError as exc:
        raise SystemExit(str(exc)) from None
    print(json.dumps(dict(result, cloud=args.cloud), indent=2))


if __name__ == "__main__":
    main()

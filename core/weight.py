from core.common import require, validate
from edge.scale.window import CFG, stable_weight
from edge.tare import FIELDS, grams, mg, net


def check(body):
    validate("Weight", body)
    gross = mg(body["gross_weight_g"])
    given = mg(body["net_weight_g"])
    parts = [mg(body[k]) for k in FIELDS]
    # The Weight contract carries no proof of an empty box. Zero always needs review.
    calculated = net(gross, *parts, confirmed_empty=True)
    require(given == calculated, 422, "WEIGHT_MISMATCH", "net_weight_g")
    require(body["has_ice_pack"] == (None if parts[1] is None else parts[1] > 0), 422, "ICE_FACT", "ice_g")
    require((body["tare_source"] == "UNKNOWN") == (None in parts), 422, "TARE_SOURCE", "tare_source")
    if any(parts):
        require(
            body["tare_record_id"] and body["tare_source"] != "NOT_APPLICABLE",
            422,
            "TARE_EVIDENCE",
            "tare_record_id",
        )
    points = body["weighing_trace_json"]
    seen = set()
    for i, p in enumerate(points):
        if i:
            require(
                points[i - 1]["seq"] < p["seq"] and points[i - 1]["mono_ms"] <= p["mono_ms"],
                422,
                "MONO_ORDER",
            )
        if p["device_seq"] is not None:
            key = (p["window_epoch"], p["device_seq"])
            require(key not in seen, 422, "DUPLICATE_DEVICE_SEQ")
            seen.add(key)
    lock = body["lock_seq"]
    confirmed_stable = False
    if lock is not None:
        ix = next((i for i, r in enumerate(points) if r["seq"] == lock and r["stable"]), -1)
        require(ix >= CFG["samples"] - 1, 422, "INVALID_LOCK", "lock_seq")
        part = points[ix + 1 - CFG["samples"] : ix + 1]
        require(
            all(
                p["device_stable"] is not False and p["window_epoch"] == part[-1]["window_epoch"]
                for p in part
            ),
            422,
            "INVALID_LOCK",
        )
        require(
            gross is not None and gross == stable_weight([(p["mono_ms"], mg(p["weight_g"])) for p in part]),
            422,
            "LOCK_MISMATCH",
            "gross_weight_g",
        )
        confirmed_stable = all(p["device_stable"] is True for p in part)
        drift = 0
        for index in range(ix + 1, len(points)):
            after = points[index]
            delta = after["mono_ms"] - points[index - 1]["mono_ms"]
            require(
                after["window_epoch"] == part[-1]["window_epoch"] and 0 < delta <= CFG["max_gap_ms"],
                422,
                "INTERRUPTED_LOCK",
                "lock_seq",
            )
            drift = drift + 1 if abs(mg(after["weight_g"]) - gross) > CFG["revoke_over_g"] * 1000 else 0
            require(drift < CFG["revoke_count"], 422, "INVALIDATED_LOCK", "lock_seq")
    return {
        "net_g": grams(calculated) if lock else None,
        "disposition": "OK" if lock and calculated and confirmed_stable else "MANUAL_REVIEW",
    }


def authorize(c, ctx, b):
    from core.identity import scopes

    return scopes(c, ctx, ["SUPERVISOR", "PACKER", "RECEIVER"])


def apply(c, ctx, b, access):
    from core.uow import Effect

    result = check(b)
    return Effect(
        result,
        "WEIGHT_CHECKED",
        "weight",
        b["weight_version"],
        detail={"disposition": result["disposition"]},
    )

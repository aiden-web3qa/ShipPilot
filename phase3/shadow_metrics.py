"""Versioned paired observation plan for the synthetic shadow lane only."""

import math
from collections import Counter, defaultdict
from hashlib import sha256
from random import Random

from core.common import digest, require

POS = {"SWAP_FRAUD", "REFUND_ONLY_ABUSE"}
NEG = {"NORMAL", "LOGISTICS_DAMAGE"}
PLAN: dict = dict(
    id="SIM-16-A",
    max_fpr_delta=0.005,
    min_recall_delta=-0.02,
    max_reviews=45,
    min_positive=20,
    min_negative=50,
    min_logistics=15,
    min_groups=25,
    min_stratum=10,
    min_stage_n=100,
    min_stage_days=14,
    max_wait_minutes=60,
    max_complaints_per100=1.0,
    bootstrap=400,
    seed=821,
    stages=[5, 20, 50],
    fixed_control=10,
    signed=False,
    synthetic=True,
)
PLAN_SHA = digest(PLAN)


def cohort(tenant, group):
    return int(sha256(f"{tenant}/{group}/SIM-16".encode()).hexdigest()[:12], 16) % 100


def blind(group, score, category, kind, seed=17):
    # Draw before revealing labels; assignment is stable on replay.
    chance = 0.35 if score < 25 else 0.65 if score < 60 else 0.95
    draw = int(digest([seed, group, category, kind])[:12], 16) / (16**12)
    return chance, draw < chance


def ratio(a, b):
    return a / b if b else None


def counts(row, lane, weighted):
    y = row["label"] in POS
    threshold = row.get("threshold", 60) if lane == "candidate" else row.get("baseline_threshold", 60)
    yes = row[lane] >= threshold
    weight = 1 / row["chance"] if weighted else 1
    key = "tp" if y and yes else "fn" if y else "fp" if yes else "tn"
    logistic = row["label"] == "LOGISTICS_DAMAGE"
    c = Counter(
        {key: weight, "logistics_n": weight * logistic, "logistics_fp": weight * (yes and logistic)}
    )
    # A physical return cannot skip receipt. Additional manual checks are counted once.
    blocked = row.get("blocked", False) or row.get("spot", False)
    manual = (
        blocked or row[lane] >= 25 or (row["kind"] == "RETURN_REFUND" and row["stage"] == "APPLICATION")
    )
    c["review"] = weight * manual
    c["inspect"] = weight * (row[lane] >= 60 and not blocked and row.get("can_wait", False))
    c["auto"] = weight * (not manual)
    if lane == "candidate":
        c["brier"] = weight * (row.get("probability", row[lane] / 100) - float(y)) ** 2
        c["prob_n"] = weight
    return c


def rates(c):
    tp, fn, fp, tn = (c[k] for k in ("tp", "fn", "fp", "tn"))
    total = tp + fn + fp + tn
    return dict(
        tp=tp,
        fn=fn,
        fp=fp,
        tn=tn,
        n=total,
        precision=ratio(tp, tp + fp),
        recall=ratio(tp, tp + fn),
        fpr=ratio(fp, tn + fp),
        rate=ratio(tp + fp, total),
        review_per_100=ratio(c["review"] * 100, total),
        logistics_n=c["logistics_n"],
        logistics_fp=c["logistics_fp"],
        logistics_fpr=ratio(c["logistics_fp"], c["logistics_n"]),
        brier=ratio(c["brier"], c["prob_n"]),
        actions=dict(auto=c["auto"], inspect=c["inspect"], manual=c["review"] - c["inspect"]),
    )


def summary(rows, lane="candidate", weighted=False):
    total: Counter = Counter()
    for row in rows:
        total.update(counts(row, lane, weighted))
    return rates(total)


def intervals(rows):
    # Sample paired account groups together, never bootstrap each arm independently.
    clusters: dict = {}
    for row in rows:
        pair = clusters.setdefault(row["group"], [Counter(), Counter()])
        for ix, lane in enumerate(("candidate", "production")):
            pair[ix].update(counts(row, lane, True))
    rng = Random(PLAN["seed"])
    data = list(clusters.values())
    values: dict[str, list[float]] = {"fpr": [], "recall": []}
    if len(data) >= 2:
        for _ in range(PLAN["bootstrap"]):
            draws = rng.choices(data, k=len(data))
            sides = []
            for ix in (0, 1):
                side: Counter = Counter()
                for pair in draws:
                    side.update(pair[ix])
                sides.append(rates(side))
            for key in values:
                a, b = sides[0][key], sides[1][key]
                if a is not None and b is not None:
                    values[key].append(a - b)

    def ci(v):
        if len(v) < 0.95 * PLAN["bootstrap"]:
            return None
        v = sorted(v)
        return [v[int(0.025 * len(v))], v[math.ceil(0.975 * len(v)) - 1]]

    return dict(groups=len(data), iterations=PLAN["bootstrap"], **{k: ci(v) for k, v in values.items()})


def compare(records):
    seen = set()
    rows = []
    unknown: Counter = Counter()
    unmatched = 0
    reasons = set()
    bands: Counter = Counter()
    eligible: Counter = Counter()
    for r in records:
        key = r["case"], r["stage"], r["cutoff"]
        require(key not in seen, 409, "DUPLICATE_PAIR")
        seen.add(key)
        if (
            not r.get("input_sha")
            or r["input_sha"] != r.get("candidate_sha")
            or r.get("candidate") is None
            or r.get("candidate_cutoff", r["cutoff"]) != r["cutoff"]
            or r.get("candidate_stage", r["stage"]) != r["stage"]
        ):
            unmatched += 1
            continue
        band = "LOW" if r["production"] < 25 else "HIGH" if r["production"] >= 60 else "MID"
        scope = "/".join((r["category"], r["stage"], r["kind"], band))
        bands[scope] += 1
        if type(r.get("chance")) not in (float, int) or not 0 < r["chance"] <= 1:
            reasons.add("BLIND_COVERAGE")
            unknown["UNSAMPLED"] += 1
            continue
        if r.get("selected") is False:
            unknown["NOT_SELECTED"] += 1
            continue
        if not r.get("mature", True) or r.get("revoked") or r.get("appeal_open"):
            unknown[
                "REVOKED" if r.get("revoked") else "APPEAL_OPEN" if r.get("appeal_open") else "IMMATURE"
            ] += 1
            continue
        if r["label"] not in POS | NEG:
            unknown[r.get("unknown") or "UNRESOLVED"] += 1
            continue
        eligible[scope] += 1
        rows.append(r)
    if unmatched:
        reasons.add("UNMATCHED")
    if not any(s.endswith("/LOW") for s in eligible) or any(not eligible[s] for s in bands):
        reasons.add("BLIND_COVERAGE")
    if any(eligible[s] < PLAN["min_stratum"] for s in bands):
        reasons.add("SMALL_STRATUM")
    if any(k != "NOT_SELECTED" for k in unknown):
        reasons.add("IMMATURE")
    a, b = summary(rows), summary(rows, "production")
    wa, wb = summary(rows, weighted=True), summary(rows, "production", True)
    ci = intervals(rows)
    if None in (a["precision"], a["recall"], a["fpr"], b["precision"], b["recall"], b["fpr"]):
        reasons.add("NO_DENOMINATOR")
    if (
        a["tp"] + a["fn"] < PLAN["min_positive"]
        or a["fp"] + a["tn"] < PLAN["min_negative"]
        or a["logistics_n"] < PLAN["min_logistics"]
        or ci["groups"] < PLAN["min_groups"]
    ):
        reasons.add("SMALL_GROUP")
    if not ci["fpr"] or ci["fpr"][1] > PLAN["max_fpr_delta"]:
        reasons.add("FPR_BOUND")
    if not ci["recall"] or ci["recall"][0] < PLAN["min_recall_delta"]:
        reasons.add("RECALL_BOUND")
    if wa["review_per_100"] is None or wa["review_per_100"] > PLAN["max_reviews"]:
        reasons.add("CAPACITY")
    if not any(
        wa[k] is not None and wb[k] is not None and (wa[k] - wb[k]) * direction > 0
        for k, direction in (("fpr", -1), ("recall", 1), ("review_per_100", -1))
    ):
        reasons.add("NO_GAIN")
    if not PLAN["signed"] or PLAN["synthetic"]:
        reasons.add("NOT_APPROVED")
    strata = defaultdict(list)
    for r in rows:
        strata["/".join((r["category"], r["stage"], r["kind"]))].append(r)
    return dict(
        status="HOLD" if reasons else "ELIGIBLE",
        reasons=sorted(reasons),
        generalizable=not PLAN["synthetic"]
        and not bool(
            reasons
            & {"BLIND_COVERAGE", "UNMATCHED", "IMMATURE", "SMALL_GROUP", "SMALL_STRATUM", "NO_DENOMINATOR"}
        ),
        candidate=a,
        production=b,
        weighted=wa,
        baseline_weighted=wb,
        delta_ci95=ci,
        plan=PLAN,
        plan_sha=PLAN_SHA,
        coverage=dict(
            total=len(records),
            matched=len(records) - unmatched,
            unmatched=unmatched,
            reviewed=len(rows),
            unknown=dict(unknown),
            strata=[dict(name=k, total=bands[k], reviewed=eligible[k]) for k in sorted(bands)],
        ),
        groups={
            k: dict(candidate=summary(v), production=summary(v, "production"))
            for k, v in sorted(strata.items())
        },
    )


def examples():
    rows = []
    for i in range(200):
        label = "SWAP_FRAUD" if i < 20 else "LOGISTICS_DAMAGE" if i < 48 else "NORMAL"
        yes = i < 16 or 20 <= i < 29
        rows.append(
            dict(
                label=label,
                production=75 if i < 15 or 20 <= i < 30 else 10,
                candidate=85 if yes else 5,
                chance=1,
                case=str(i),
                stage="APPLICATION",
                kind="REFUND_ONLY",
                category="BERRY",
                cutoff="SIM",
                group=str(i // 2),
                input_sha=str(i),
                candidate_sha=str(i),
                blocked=i % 11 == 0,
            )
        )
    return rows


def example():
    # No baseline was supplied with the handbook matrix.
    result = summary(examples())
    return {k: result[k] for k in ("tp", "fp", "tn", "fn", "precision", "recall", "fpr", "rate", "n")}


def next_stage(stage, batch):
    require(stage in (0, *PLAN["stages"]), 422, "INVALID_STAGE")
    if any(
        type(batch.get(k)) not in (float, int) or not math.isfinite(batch[k])
        for k in ("n", "manual", "days", "complaints", "wait_minutes", "fpr_delta", "recall_delta")
    ):
        return 0, "MISSING_METRIC"
    if (
        batch["n"] <= 0
        or not 0 <= batch["manual"] <= batch["n"]
        or not 0 <= batch["complaints"] <= batch["n"]
    ):
        return 0, "MISSING_METRIC"
    if batch["fpr_delta"] > PLAN["max_fpr_delta"]:
        return 0, "FALSE_POSITIVES"
    if batch["recall_delta"] < PLAN["min_recall_delta"]:
        return 0, "RECALL"
    if (
        batch["wait_minutes"] > PLAN["max_wait_minutes"]
        or batch["manual"] * 100 > PLAN["max_reviews"] * batch["n"]
    ):
        return 0, "BACKLOG"
    if batch["complaints"] * 100 > PLAN["max_complaints_per100"] * batch["n"]:
        return 0, "HARM"
    if batch.get("drift") or not batch.get("authorized") or not batch.get("explainable"):
        return 0, "INVALID_INPUT"
    if not batch["mature"] or batch["days"] < PLAN["min_stage_days"] or batch["n"] < PLAN["min_stage_n"]:
        return stage, "WAIT"
    return {0: 5, 5: 20, 20: 50, 50: 50}[stage], "MONITOR"


def rehearse():
    batch = dict(
        fpr_delta=-0.01,
        recall_delta=0.01,
        manual=36,
        n=120,
        wait_minutes=16,
        complaints=0,
        days=14,
        mature=True,
        authorized=True,
        explainable=True,
    )
    history = []
    groups = {str(i): cohort("DEMO", str(i)) for i in range(300)}
    assigned: dict[str, bool] = {}
    stage = 0
    for i in range(4):
        row = dict(batch)
        if i == 3:
            row["fpr_delta"] = 0.04
        stage, reason = next_stage(stage, row)
        previous = assigned.copy()
        for case, slot in groups.items():
            assigned.setdefault(case, slot < stage)
        history.append(
            dict(
                stage=stage,
                reason=reason,
                observations=row,
                sticky=all(previous[k] == assigned[k] for k in previous),
                new_group_count=sum(s < stage for s in groups.values()),
            )
        )
    return dict(
        status="RULE",
        reason=history[-1]["reason"],
        stages=[r["stage"] for r in history],
        history=history,
        holdout=all(not assigned[k] for k, s in groups.items() if s >= 90),
        sticky=all(x["sticky"] for x in history),
        simulated=True,
    )

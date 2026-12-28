"""Small reproducible training exercise. No customer data or label from production is fitted."""

import math
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from hashlib import sha256
from random import Random
from threading import Lock

from core.common import digest
from phase3 import shadow_metrics as metrics

FEATURE_VERSION = "SIM-16-F1"
SEED = 1605
ORIGIN = datetime(2025, 1, 1, tzinfo=UTC)
FIELDS = ("refund", "fraction", "units", "lines", "berry", "post", "known_delta", "missing_delta", "facts")
FAMILIES = {
    "售后类型": [0],
    "申请占比及数量": [1, 2, 3],
    "商品品类": [4],
    "复核阶段": [5],
    "复称可用性与差异": [6, 7],
    "独立确认项数": [8],
}
LOCK = Lock()


def features(s):
    # Strict allow-list. Never read human outcomes or later inspection fields at application.
    lines = s["lines"]
    units = sum(line["qty"] for line in lines)
    requested = sum(line["requested"] for line in lines)
    post = s["stage"] == "AFTER_INSPECTION"
    eligible = post and s.get("comparison", {}).get("outcome") == "CHECKED"
    delta = int(eligible and bool(s["comparison"]["points"]))
    facts = len(s.get("facts", [])) if post else 0
    return [
        int(s["scope"] == "REFUND_ONLY"),
        requested / units if units else -1,
        units,
        len(lines),
        int(bool(lines) and all(line["category"] == "BERRY" for line in lines)),
        int(post),
        delta,
        int(not eligible),
        facts,
    ]


def demo(i):
    rng = Random(SEED + i * 41)
    units = rng.choice([1, 2, 2, 3, 4, 8, 10])
    refund = rng.random() < 0.38
    after = not refund and rng.random() < 0.5
    qty = rng.randint(1, units)
    category = rng.choice(["BERRY", "CITRUS"])
    snap = dict(
        scope="REFUND_ONLY" if refund else "FULL",
        stage="AFTER_INSPECTION" if after else "APPLICATION",
        lines=[dict(qty=units, requested=qty, category=category)],
        facts=[{"code": "S01"}] if after and rng.random() < 0.15 else [],
        comparison=dict(
            outcome="CHECKED" if rng.random() > 0.2 else "UNKNOWN", points=25 if rng.random() < 0.22 else 0
        ),
    )
    x = features(snap)
    # Deliberate simulated separation. Reference labels are independent from platform actions.
    risk = 0.89 if refund and qty == units else 0.72 if x[8] or x[6] else 0.15 if refund else 0.045
    label = (
        ("REFUND_ONLY_ABUSE" if refund else "SWAP_FRAUD")
        if rng.random() < risk
        else ("NORMAL" if rng.random() < 0.7 else "LOGISTICS_DAMAGE")
    )
    when = ORIGIN + timedelta(days=i // 12)
    return dict(
        case=f"SIM-{i}",
        time=when,
        group=f"G{i // 3}",
        duplicate=f"D{i // 2}",
        order=f"O{i}",
        snap=snap,
        x=x,
        category=category,
        label=label,
        platform="REFUND_GRANTED" if rng.random() < 0.45 else "PENDING",
        stage=snap["stage"],
        kind="REFUND_ONLY" if refund else "RETURN_REFUND",
        production=min(100, 30 * x[8] + 25 * x[6]),
        blocked=bool(after and x[7]),
    )


def partition(items, valid_start, test_start):
    # Union transitive collisions across group, order and near-duplicate identities.
    parent = list(range(len(items)))

    def find(i):
        while i != parent[i]:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    seen: dict = {}
    for i, row in enumerate(items):
        for field in ("group", "order", "duplicate"):
            if row.get(field):
                other = seen.setdefault((field, row[field]), i)
                parent[find(i)] = find(other)
    choices = [2 if r["time"] >= test_start else 1 if r["time"] >= valid_start else 0 for r in items]
    latest: dict[int, int] = {}
    for i, k in enumerate(choices):
        latest[find(i)] = max(k, latest.get(find(i), 0))
    result: dict[str, list] = {k: [] for k in ("train", "valid", "test", "excluded")}
    for i, k in enumerate(choices):
        result[("train", "valid", "test")[k] if latest[find(i)] == k else "excluded"].append(items[i])
    return result


def binary(rows):
    return [int(r["label"] in metrics.POS) for r in rows]


def matrices(rows):
    import numpy as np

    return np.array([r["x"] for r in rows], dtype=float)


def points(value):
    return int(math.floor(value * 100 + 0.5))


@lru_cache(maxsize=1)
def _fit():
    import lightgbm as lgb
    import numpy as np
    import sklearn
    from sklearn.ensemble import IsolationForest
    from sklearn.linear_model import LogisticRegression

    sets = partition(
        [demo(i) for i in range(3000)], ORIGIN + timedelta(days=150), ORIGIN + timedelta(days=200)
    )
    train, valid = sets["train"], sets["valid"]
    x = matrices(train)
    config = dict(
        objective="binary",
        seed=SEED,
        num_threads=1,
        num_leaves=10,
        min_data_in_leaf=30,
        deterministic=True,
        force_col_wise=True,
        verbosity=-1,
        learning_rate=0.1,
    )
    trees = 36
    booster = lgb.train(
        config, lgb.Dataset(x, label=binary(train), feature_name=list(FIELDS)), num_boost_round=trees
    )
    anomaly = IsolationForest(n_estimators=40, max_samples=256, random_state=SEED, n_jobs=1).fit(x)
    # Calibrator uses the earlier validation dates; threshold uses the next half, never the test rows.
    cal, threshold_rows = valid[:300], valid[300:]
    raw = booster.predict(matrices(cal), raw_score=True, num_threads=1)
    scale = LogisticRegression(random_state=SEED).fit(np.asarray(raw).reshape(-1, 1), binary(cal))
    scores = scale.predict_proba(
        np.asarray(booster.predict(matrices(threshold_rows), raw_score=True, num_threads=1)).reshape(-1, 1)
    )[:, 1]

    def loss(threshold):
        return sum(
            (3 if not y else 1)
            for p, y in zip(scores, binary(threshold_rows), strict=True)
            if (points(p) >= threshold) != bool(y)
        )

    threshold = min((55, 60, 65, 70, 75, 80), key=loss)
    split = {
        k: dict(
            n=len(v),
            start=v[0]["time"].date().isoformat() if v else None,
            end=v[-1]["time"].date().isoformat() if v else None,
            groups=len({r["group"] for r in v}),
            cases_sha=digest([r["case"] for r in v]),
        )
        for k, v in sets.items()
    }
    meta = dict(
        features=FEATURE_VERSION,
        seed=SEED,
        columns=list(FIELDS),
        split=split,
        booster=config,
        trees=trees,
        lightgbm=lgb.__version__,
        sklearn=sklearn.__version__,
        numpy=np.__version__,
        threshold=threshold,
        weights=sha256(booster.model_to_string().encode()).hexdigest(),
        calibration=dict(
            kind="Platt", slope=float(scale.coef_[0, 0]), intercept=float(scale.intercept_[0]), n=len(cal)
        ),
        anomaly=dict(
            name="IsolationForest", n_estimators=40, max_samples=256, direction="lower_more_unusual"
        ),
        training_sha=digest([[r["case"], r["group"], r["x"], r["label"]] for r in train]),
        plan_sha=metrics.PLAN_SHA,
    )
    meta["id"] = digest(meta)
    return booster, scale, anomaly, meta, sets


def _predict(s):
    import numpy as np

    booster, scale, anomaly, meta, _ = _fit()
    x = features(s)
    data = np.asarray([x], dtype=float)
    contrib = booster.predict(data, pred_contrib=True, num_threads=1)[0]
    raw = float(booster.predict(data, raw_score=True, num_threads=1)[0])
    prob = float(scale.predict_proba([[raw]])[0, 1])
    if not math.isclose(raw, float(sum(contrib)), abs_tol=1e-8):
        return {"fallback": "EXPLANATION"}
    explanations: list[dict] = []
    for name, ids in FAMILIES.items():
        delta = float(sum(contrib[k] for k in ids))
        explanations.append(
            dict(
                name=name,
                delta=delta,
                direction="增加" if delta > 0 else "降低" if delta < 0 else "无变化",
                values={FIELDS[k]: x[k] for k in ids},
            )
        )
    explanations.sort(key=lambda entry: -abs(entry["delta"]))
    score = points(prob)
    recommendation = "MANUAL_REVIEW"
    if not s.get("blocks") and not s.get("missing"):
        if score < 25 and s["scope"] == "REFUND_ONLY":
            recommendation = "AUTO_APPROVE"
        elif (
            score >= 60
            and s.get("can_wait")
            and s["stage"] == "APPLICATION"
            and s["scope"] != "REFUND_ONLY"
        ):
            recommendation = "INSPECT_FIRST"
    return dict(
        score=score,
        probability=prob,
        iforest_score=float(anomaly.score_samples(data)[0]),
        recommendation=recommendation,
        weights=meta["weights"],
        model=meta["id"],
        raw=raw,
        base=float(contrib[-1]),
        scale="raw_log_odds",
        top=explanations[:3],
        other=sum(e["delta"] for e in explanations[3:]),
        threshold=meta["threshold"],
        alert=score >= meta["threshold"],
        fallback=None,
    )


def predict(snapshot, version=FEATURE_VERSION, *, drift=False):
    if version != FEATURE_VERSION:
        return dict(fallback="FEATURE_VERSION")
    if drift:
        return dict(fallback="DRIFT")
    if snapshot.get("stage") not in ("APPLICATION", "AFTER_INSPECTION"):
        return dict(fallback="SCENE")
    lines = snapshot.get("lines", [])
    if not lines or any(row.get("category") not in {"BERRY", "CITRUS"} for row in lines):
        return dict(fallback="CATEGORY")
    with LOCK:
        try:
            return _predict(snapshot)
        except (ImportError, ValueError, KeyError, OSError, RuntimeError, TypeError, ArithmeticError):
            return dict(fallback="MODEL_UNAVAILABLE")


@lru_cache(maxsize=1)
def experiment():
    import numpy as np

    with LOCK:
        booster, scale, anomaly, meta, sets = _fit()
        test = sets["test"]
        x = matrices(test)
        raw = booster.predict(x, raw_score=True, num_threads=1)
        probabilities = scale.predict_proba(np.asarray(raw).reshape(-1, 1))[:, 1]
        anomalies = anomaly.score_samples(x)
        records = []
        for row, p in zip(test, probabilities, strict=True):
            prob, selected = metrics.blind(row["case"], row["production"], row["category"], row["kind"])
            sha = digest(row["x"])
            records.append(
                dict(
                    case=row["case"],
                    group=row["group"],
                    kind=row["kind"],
                    stage=row["stage"],
                    category=row["category"],
                    production=row["production"],
                    candidate=points(p),
                    probability=float(p),
                    selected=selected,
                    cutoff=row["time"].isoformat(),
                    blocked=row["blocked"],
                    spot=int(digest(["audit", row["case"]])[:8], 16) % 100 < 3,
                    label=row["label"] if selected else None,
                    unknown="NOT_SELECTED",
                    input_sha=sha,
                    candidate_sha=sha,
                    chance=prob,
                    threshold=meta["threshold"],
                    can_wait=row["kind"] == "RETURN_REFUND" and row["stage"] == "APPLICATION",
                )
            )
    result = metrics.compare(records)
    result["sample_digest"] = digest(records)
    result["blind_draws"] = [
        {
            k: r[k]
            for k in (
                "case",
                "group",
                "category",
                "kind",
                "stage",
                "cutoff",
                "chance",
                "selected",
                "input_sha",
            )
        }
        for r in records
    ]
    result.update(
        model=meta,
        simulation=True,
        example=metrics.example(),
        drill=metrics.rehearse(),
        anomalies=dict(
            minimum=float(min(anomalies)), maximum=float(max(anomalies)), for_sampling_only=True
        ),
        labels=dict(
            positive=sorted(metrics.POS),
            negative=sorted(metrics.NEG),
            unknown=["CONFLICT", "IMMATURE", "REVOKED", "APPEAL_OPEN", "INCONCLUSIVE"],
        ),
    )
    return result


def manifest():
    with LOCK:
        return {
            k: [
                dict(
                    case=r["case"],
                    order=r["order"],
                    group=r["group"],
                    duplicate=r["duplicate"],
                    cutoff=r["time"].isoformat(),
                    stage=r["stage"],
                    category=r["category"],
                )
                for r in rows
            ]
            for k, rows in _fit()[-1].items()
        }

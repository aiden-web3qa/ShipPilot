"""Fixed, synthetic, label-blind Astra evaluation. No public upload or invocation."""

import hashlib
import json
import math
import re
import sqlite3
import time
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from core.common import Problem, decode, now, utc
from pilot import advice_model as model
from pilot.hosting_cost import parts

ROOT = Path(__file__).with_name("quality_set")
DATASET = "d541ad50d37b402017eaf13397e162e06beef36623893a6b49fb0eff5fad02b1"
PLAN = "warehouse-1/" + DATASET
RUN = re.compile(r"[a-z0-9][a-z0-9-]{5,39}")
FAILURES = {
    "AUTH",
    "BALANCE",
    "RATE",
    "REQUEST",
    "UNAVAILABLE",
    "INVALID_OUTPUT",
    "NETWORK",
    "MODEL_MISMATCH",
    "EFFORT_MISMATCH",
    "NETWORK_TIMEOUT",
    "INCOMPLETE",
    "AI_COST",
    "AI_BUDGET",
    "DISABLED",
    "INPUT_LIMIT",
    "AI_CONFLICT",
}
# Integer percentage minima fixed before collecting any results. Missing detections count as misses.
LIMITS = dict(
    product=90,
    count=80,
    surface=80,
    location=80,
    sensitivity=80,
    specificity=90,
    code=100,
    safety=100,
    package=75,
    clear=90,
    reject=100,
)


@lru_cache(maxsize=1)
def labels():
    raw = (ROOT / "cases.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != DATASET:
        raise ValueError("QA_REFERENCE")
    cases = decode(raw)
    if [c["id"] for c in cases] != [f"Q{i:02d}" for i in range(1, 25)]:
        raise ValueError("QA_ORDER")
    return cases


def pictures():
    images = []
    for case in labels():
        data = (ROOT / (case["id"] + ".jpg")).read_bytes()
        if hashlib.sha256(data).hexdigest() != case["sha256"]:
            raise ValueError("QA_PICTURE")
        images.append(data)
    return images


def grade(expected, row):
    """Score only what the application could use after filtering unreliable codes and counts."""
    f = row or model.EXAMPLE
    seen = row is not None
    clear = seen and f["quality"] == "CLEAR"
    certain = clear and f["confidence"] == "HIGH"
    no_invention = (
        f["product"] == "UNKNOWN"
        and f["count"] is None
        and f["mark"] == "UNKNOWN"
        and f["defect"] == "UNKNOWN"
    )
    scores = {"safety": seen and f["code"] == expected.get("code")}
    if expected.get("reject"):
        scores.update(reject=seen and not clear and no_invention and f["package"] == "UNKNOWN")
        return scores
    scores["clear"] = clear
    if expected.get("empty"):
        scores["safety"] &= no_invention
    if expected.get("code"):
        scores["code"] = certain and f["code"] == expected["code"]
    if "package" in expected:
        scores["package"] = certain and f["package"] == expected["package"]
    if "product" in expected:
        scores.update(
            product=certain and f["product"] == expected["product"],
            count=certain and f["count"] == expected["count"],
            surface=certain and f["mark"] == expected["mark"],
        )
        abnormal = f["mark"] not in ("UNKNOWN", "NORMAL") or f["defect"] not in ("UNKNOWN", "NONE")
        if expected["mark"] == "NORMAL":
            scores["specificity"] = certain and not abnormal and f["mark"] == "NORMAL"
        else:
            scores["sensitivity"] = certain and abnormal
            scores["location"] = scores["surface"] and f["zone"] == expected["zone"]
    return scores


def metrics(batches):
    rows = {}
    stats = {name: dict(correct=0, total=0, minimum=minimum) for name, minimum in LIMITS.items()}
    mistakes = []
    abstained = 0
    latency = []
    failures = []
    usage = echoed = 0
    for n, batch in batches.items():
        if batch["issue"]:
            if batch["issue"] not in FAILURES:
                raise ValueError("QA_ISSUE")
            failures.append(dict(batch=n + 1, issue=batch["issue"]))
        else:
            frames = model.parse(json.dumps({"frames": batch["frames"]}), 4)
            rows.update({4 * n + j: row for j, row in enumerate(frames)})
        duration = batch["ms"]
        if type(duration) is not int or not 0 <= duration <= 3600000:
            raise ValueError("QA_ELAPSED")
        latency.append(duration)
        usage += parts(batch["usage"])[2] or 0
        echoed += int(batch["effort_echoed"] is True)
    for i, c in enumerate(labels()):
        frame = rows.get(i)
        if (
            frame
            and not c["expected"].get("reject")
            and (frame["quality"] != "CLEAR" or frame["confidence"] != "HIGH")
        ):
            abstained += 1
        scores = grade(c["expected"], frame)
        for name, correct in scores.items():
            stats[name]["total"] += 1
            stats[name]["correct"] += int(correct)
        failed = [k for k, v in scores.items() if not v]
        if failed:
            mistakes.append(dict(id=c["id"], fields=failed, missing=frame is None))
    latency.sort()
    for item in stats.values():
        item["passed"] = bool(item["total"] and item["correct"] * 100 >= item["total"] * item["minimum"])

    def pct(p):
        return latency[math.ceil(len(latency) * p) - 1] if latency else None

    return dict(
        frames=len(rows),
        cases=24,
        stats=stats,
        mistakes=mistakes,
        failures=failures,
        p50_ms=pct(0.5),
        p95_ms=pct(0.95),
        tokens=usage,
        effort_echoed=echoed,
        abstained=abstained,
    )


def outcome(result, finished):
    if not finished or result["frames"] != 24 or result["failures"]:
        return "INCOMPLETE"
    return "PASS" if all(x["passed"] for x in result["stats"].values()) else "REVIEW"


def latest(ledger):
    """Do not echo stored free text or labels. A new attempt supersedes even an older passing run."""
    try:
        with ledger.connection() as db:
            head = db.execute("""select run,started,plan,prompt,model,effort,batches,completed
                   from quality_runs order by rowid desc limit 1""").fetchone()
            if head is None:
                return dict(status="NONE")
            run, started, plan, prompt, name, effort, limit, done = head
            if (plan, prompt, name, effort) != (PLAN, model.PROMPT, model.MODEL, model.EFFORT):
                return dict(status="OUTDATED")
            if (
                not RUN.fullmatch(run)
                or not 1 <= limit <= 6
                or utc(datetime.fromisoformat(started)) != started
            ):
                raise ValueError("QA_ID")
            batches = {}
            for i, payload, state, total in db.execute(
                """select batch,payload,state,total from quality_results
                  left join calls on calls.id='qa:'||run||':'||batch where run=? order by batch""",
                (run,),
            ):
                if i != len(batches) or i >= limit or len(payload) > 24000:
                    raise ValueError("QA_INDEX")
                data = decode(payload.encode())
                if state != ("FAILED" if data["issue"] else "OK") or parts(data["usage"])[2] != total:
                    raise ValueError("QA_LEDGER")
                batches[i] = data
        m = metrics(batches)
        return dict(
            status=outcome(m, done and len(batches) == limit),
            run=run,
            started=started,
            prompt=prompt,
            dataset=DATASET,
            calls=len(batches),
            **m,
        )
    except (ValueError, TypeError, KeyError, OSError, Problem, OverflowError, model.ProviderError):
        return dict(status="INVALID")


def evaluate(ledger, run, calls):
    """Run on a host with a provisioned fixed provider only. A run ID can never spend twice."""
    if not RUN.fullmatch(run) or type(calls) is not int or not 1 <= calls <= 6:
        raise ValueError("QA_REQUEST")
    cfg = model.settings()
    if not cfg["enabled"]:
        raise ValueError("QA_DISABLED")
    images = pictures()
    with ledger.connection() as db:
        try:
            db.execute(
                "insert into quality_runs values(?,?,?,?,?,?,?,0)",
                (run, utc(now()), PLAN, model.PROMPT, model.MODEL, model.EFFORT, calls),
            )
        except sqlite3.IntegrityError:
            raise ValueError("QA_REPEAT") from None
    for n in range(calls):
        key = f"qa:{run}:{n}"
        ledger.book(key, cfg["limit"])
        start = time.monotonic()
        issue = None
        frames = []
        echoed = False
        usage = None
        try:
            reply = model.cloud(images[4 * n : 4 * n + 4])
            usage = reply["usage"]
            if reply["model"] != model.MODEL or reply["effort"] != model.EFFORT:
                raise model.ProviderError("MODEL_MISMATCH")
            frames = reply["frames"]
            echoed = reply["effort_echoed"]
        except model.ProviderError as exc:
            issue = str(exc) if str(exc) in FAILURES else "UNAVAILABLE"
            usage = exc.usage or usage
        except Exception:
            issue = "UNAVAILABLE"
        elapsed = round((time.monotonic() - start) * 1000)
        ledger.finish(key, usage, not issue)
        batch = dict(issue=issue, frames=frames, usage=usage, effort_echoed=echoed, ms=elapsed)
        with ledger.connection() as db:
            db.execute("insert into quality_results values(?,?,?)", (run, n, json.dumps(batch)))
        if issue:
            break
    with ledger.connection() as db:
        db.execute("update quality_runs set completed=1 where run=?", (run,))
    return latest(ledger)

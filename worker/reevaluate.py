"""Rebuild invalidated projections. A newer case revision supersedes a queued request."""

from uuid import uuid4

from core import cases
from core.rules.evaluate import evaluate
from worker.claim import Queue


def drain(dsn, tenant, limit=40):
    q = Queue(dsn, tenant)
    total = 0

    def refresh(c, row):
        r = cases.case(c, row["return_id"])
        if r["version"] == row["version"] and r["status"] not in ("CLOSED", "CANCELLED"):
            evaluate(c, r)

    for _ in range(limit):
        job = q.claim("REEVALUATE", "refresh-" + str(uuid4()), 60)
        if not job:
            break
        try:
            if q.finish(job, lambda c, ref=job["input_ref"]: refresh(c, ref)):
                total += 1
        except Exception:
            q.fail(job, "REFRESH_FAILED")
            raise
    return total

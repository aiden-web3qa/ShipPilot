"""Latency for full, distinct synthetic return requests. No production data or real orders."""

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns

import httpx

sys.path.insert(0, str(Path.cwd()))
from lab.cluster import temporary
from lab.runtime import laboratory
from lab.server import serve
from phase3.runtime import running
from tests.test_returns import create
from tests.test_service import key

for k in list(os.environ):
    if k.startswith("CELERY_") or k == "P2_REDIS_URL":
        os.environ.pop(k)
dest = Path("artifacts/extra-check/timing")
dest.mkdir(exist_ok=True, parents=True)


def quantile(times, q):
    return sorted(times)[ceil(len(times) * q) - 1]


def main():
    with (
        TemporaryDirectory(prefix="qa-cycle-") as root,
        temporary() as owner,
        laboratory(owner, Path(root), pilot=True) as env,
        serve(env.app) as url,
        running(env),
        httpx.Client(base_url=url, trust_env=False, timeout=30) as h,
    ):

        def submit(item):
            i, b = item
            idem = key()
            headers = env.headers("adapter", idem)
            started = perf_counter_ns()
            response = h.post("/v1/returns", headers=headers, json=b)
            elapsed = round((perf_counter_ns() - started) / 1e6, 3)
            assert response.status_code == 201, (response.status_code, response.text[:160])
            obj = response.json()
            evaluation = obj["latest_eval"]
            assert evaluation["eval_id"] and obj["return_id"] == b["return_id"], list(obj)
            return (i, elapsed, evaluation["eval_id"], b, idem)

        summary = []
        seen = set()
        for idx, threads in enumerate((1, 4)):
            inputs = [(i, create("qa" + str(idx) + "n" + str(i), h, env)) for i in range(100)]
            with ThreadPoolExecutor(max_workers=threads) as pool:
                results = list(pool.map(submit, inputs))
            assert len({item[2] for item in results} - seen) == len(results)
            seen.update(item[2] for item in results)
            for _, _, eid, body, idem in results[::10]:
                r = h.post("/v1/returns", headers=env.headers("adapter", idem), json=body)
                assert r.status_code in (200, 201) and r.json()["latest_eval"]["eval_id"] == eid
            times = [item[1] for item in results]
            s = dict(
                threads=threads,
                count=len(results),
                distinct=len(set(x[2] for x in results)),
                status_201=len(times),
                p50_ms=quantile(times, 0.50),
                p95_ms=quantile(times, 0.95),
                max_ms=max(times),
                over_2s=sum(t > 2000 for t in times),
                idempotent_retries=10,
            )
            print(s, flush=True)
            summary.append(s)
            (dest / f"elapsed-{threads}.json").write_text(json.dumps(times), "utf8")
    assert not env.assist.failures and not env.shadow_errors and not env.stamp_errors
    (dest / "performance.json").write_text(
        json.dumps(
            dict(
                simulated=True,
                results=summary,
                distinct=len(seen),
                scope="POST /v1/returns, loopback, generated cases, order preparation and retries excluded",
            ),
            indent=2,
        ),
        "utf8",
    )
    assert all(r["p95_ms"] < 2000 for r in summary)


if __name__ == "__main__":
    main()

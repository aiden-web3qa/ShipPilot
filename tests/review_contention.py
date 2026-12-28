"""Optional concurrency exercise. Run explicitly and keep separate from the fixed case inventory."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from core.common import now, utc
from tests.test_returns import balance
from tests.test_service import key
from tests.test_workflow24 import case
from tests.test_workflow24 import warehouse as warehouse


def test_review_and_outcome_contention(warehouse, tmp_path):
    env, http = warehouse
    events = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        for n in range(12):
            b, r = case(warehouse, "parallel" + str(n))
            path = "/v1/returns/" + b["return_id"]
            opinion = dict(
                case_version=1, eval_id=r["latest_eval"]["eval_id"], reason="模拟多人复核", evidence_ids=[]
            )
            reviews = [
                (actor, key(), dict(opinion, action=action))
                for actor, action in [
                    ("reviewer", "REQUEST_INFO"),
                    ("lead", "ESCALATE"),
                    ("both", "REQUEST_INFO"),
                ]
            ]

            def wave(endpoint, calls, path=path):
                start = Barrier(len(calls))

                def call(item):
                    actor, idem, body = item
                    start.wait(timeout=10)
                    return http.post(path + endpoint, headers=env.headers(actor, idem), json=body)

                return list(pool.map(call, calls))

            decisions = wave("/reviews", reviews)
            codes = [x.status_code for x in decisions]
            assert sorted(codes) == [200, 409, 409], [x.text for x in decisions]
            assert all(x.json()["code"] == "STALE_VERSION" for x in decisions if x.status_code == 409)
            i = codes.index(200)
            ok = decisions[i].json()
            assert ok["version"] == 2
            assert wave("/reviews", [reviews[i]])[0].json() == ok
            with env.app.state.db.transaction("DEMO") as c:
                assignment = c.execute(
                    "select count(*) n from assignment where return_id=%s and state='OPEN'",
                    (b["return_id"],),
                ).fetchone()["n"]
                assert assignment == 1
            close = dict(
                case_version=2,
                source="PLATFORM",
                reference="synthetic-" + str(n),
                round_no=1,
                occurred_at=utc(now()),
                outcome_code="NO_REFUND",
            )
            receipts = wave("/outcomes", [("adapter", key(), close) for _ in range(2)])
            assert all(
                x.status_code == 200 and x.json()["version"] == 3 and x.json()["status"] == "CLOSED"
                for x in receipts
            )
            assert balance(env, b) == (1, 0, 0)
            with env.app.state.db.transaction("DEMO") as c:
                applied = c.execute(
                    "select count(*) n from outcome_inbox where return_id=%s and state='APPLIED'",
                    (b["return_id"],),
                ).fetchone()["n"]
                assert applied == 1
                assert not c.execute(
                    "select 1 from assignment where return_id=%s and state='OPEN'", (b["return_id"],)
                ).fetchone()
            events.append(
                dict(
                    return_id=b["return_id"],
                    http=codes,
                    winner=reviews[i][0],
                    review_version=ok["version"],
                    open_after_replay=assignment,
                    applied=applied,
                    final_version=receipts[0].json()["version"],
                    balance=balance(env, b),
                )
            )
    target = Path(os.environ.get("P1_EXTRA_REPORT", tmp_path))
    target.mkdir(exist_ok=True, parents=True)
    (target / "contention.json").write_text(json.dumps(events, indent=2) + "\n", "utf8")

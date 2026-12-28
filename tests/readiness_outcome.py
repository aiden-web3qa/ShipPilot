"""Keep unsettled platform receipts intact across review, settlement and replay."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from core.common import now, utc
from tests.test_returns import balance, change, create, submit
from tests.test_service import key
from tests.test_workflow24 import case, get, post


def receipt(code="REFUNDED", version=1):
    return dict(
        case_version=version,
        source="PLATFORM",
        outcome_code=code,
        reference=key(),
        occurred_at=utc(now()),
        round_no=1,
    )


def open_tasks(env, rid):
    with env.app.state.db.transaction("DEMO") as c:
        return c.execute(
            "select task_id,reason from assignment where return_id=%s and state='OPEN' order by task_id",
            (rid,),
        ).fetchall()


def inbox(env, rid):
    with env.app.state.db.transaction("DEMO") as c:
        return c.execute(
            "select reference,state from outcome_inbox where return_id=%s order by reference", (rid,)
        ).fetchall()


def decided(env, body):
    # Seed only the internal decision, leaving the HTTP settlement path unmodified.
    with env.app.state.db.transaction("DEMO") as c:
        c.execute("update return_case set status='DECIDED' where return_id=%s", (body["return_id"],))


def test_readiness_platform_cannot_cancel_decided_case(env, http):
    line = env, http
    body, _ = case(line, "decided-guard")
    decided(env, body)
    path = "returns/" + body["return_id"]
    rejected = change(http, env, body, "CANCEL")
    assert rejected.status_code == 409 and rejected.json()["code"] == "TERMINAL"
    assert get(line, path)["status"] == "DECIDED"
    assert balance(env, body) == (1, 1, 0)
    result = dict(receipt("CLOSE"), source="AUTHORIZED_INTERNAL")
    assert post(line, path + "/outcomes", result, "both")["status"] == "CLOSED"


@pytest.mark.parametrize(
    "attempt", ["manual", "CANCEL", "FULFILL", "NO_REFUND", "CLOSE", "REFUNDED", "internal"]
)
def test_readiness_pending_platform_result_cannot_be_bypassed(env, http, attempt):
    line = env, http
    body, original = case(line, "guard-" + attempt)
    rid = body["return_id"]
    path = "returns/" + rid
    if attempt == "internal":
        decided(env, body)
    result = receipt()
    before = post(line, path + "/outcomes", result, "adapter")
    assert post(line, path + "/outcomes", result, "adapter") == before
    pending = open_tasks(env, rid)
    assert len(pending) == 1 and pending[0]["reason"] == "逐行核实履约数量"
    if attempt == "manual":
        cancel = dict(
            case_version=1,
            eval_id=original["latest_eval"]["eval_id"],
            evidence_ids=[],
            action="CANCEL",
            reason="cancel",
        )
        rejected = post(line, path + "/reviews", cancel, "reviewer", 409)
    elif attempt in ("CANCEL", "FULFILL"):
        response = change(http, env, body, attempt)
        assert response.status_code == 409
        rejected = response.json()
    else:
        other = receipt(attempt)
        if attempt == "internal":
            other = dict(receipt("CLOSE"), source="AUTHORIZED_INTERNAL")
        rejected = post(
            line, path + "/outcomes", other, "both" if attempt == "internal" else "adapter", 409
        )
    assert rejected["code"] == "ALLOCATION_PENDING"
    assert get(line, path) == before
    assert balance(env, body) == (1, 1, 0)
    assert open_tasks(env, rid) == pending
    assert inbox(env, rid) == [dict(reference=result["reference"], state="PENDING")]


@pytest.mark.parametrize("code", ["REFUNDED", "PARTIAL", "FULFILLED"])
def test_readiness_only_original_outcome_can_close_after_allocation(env, http, code):
    line = env, http
    body = create("allocate-" + code, http, env, 2)
    body["lines"][0]["quantity"] = 2
    assert submit(http, env, body).is_success
    rid = body["return_id"]
    path = "returns/" + rid
    result = receipt(code)
    post(line, path + "/outcomes", result, "adapter")
    used = 1 if code == "PARTIAL" else 2
    fact = dict(
        case_version=1,
        action="RECORD",
        code="ALLOCATION",
        reason="核对数量",
        lines=[dict(body["lines"][0], quantity=used)],
        source_ref=result["reference"],
        evidence_ids=[],
        fact_id=None,
    )
    fid = post(line, path + "/facts", fact, "reviewer", 201)["fact_id"]
    post(line, path + "/facts", dict(fact, action="CONFIRM", fact_id=fid, case_version=2), "both", 201)
    other = post(line, path + "/outcomes", receipt("NO_REFUND", 3), "adapter", 409)
    assert other["code"] == "ALLOCATION_PENDING"
    assert balance(env, body) == (2, 2, 0)
    result["case_version"] = 3
    closed = post(line, path + "/outcomes", result, "adapter")
    assert closed["status"] == "CLOSED" and closed["version"] == 4
    assert post(line, path + "/outcomes", result, "adapter") == closed
    assert change(http, env, body, "CANCEL", 4).status_code == 409
    assert balance(env, body) == (2, 0, used)
    assert inbox(env, rid) == [dict(reference=result["reference"], state="APPLIED")]


def test_readiness_concurrent_outcome_claims_leave_one_pending_receipt(env, http):
    body, _ = case((env, http), "concurrent-receipt")
    rid = body["return_id"]
    start = Barrier(2)

    def send(item):
        start.wait(timeout=10)
        return http.post(
            "/v1/returns/" + rid + "/outcomes", json=item, headers=env.headers("adapter", key())
        )

    with ThreadPoolExecutor(max_workers=2) as threads:
        responses = list(threads.map(send, [receipt(), receipt()]))
    assert sorted(r.status_code for r in responses) == [200, 409]
    assert next(r.json()["code"] for r in responses if r.status_code == 409) == "ALLOCATION_PENDING"
    assert len(inbox(env, rid)) == len(open_tasks(env, rid)) == 1
    assert balance(env, body) == (1, 1, 0)


@pytest.mark.parametrize("transfer", [False, True])
def test_readiness_allocation_work_cannot_be_completed_manually(env, http, transfer):
    from datetime import timedelta

    line = env, http
    body, _ = case(line, "work-guard-" + str(transfer))
    rid = body["return_id"]
    post(line, "returns/" + rid + "/outcomes", receipt(), "adapter")
    row = next(
        task
        for task in post(line, "work/search", dict(state="OPEN", limit=100, cursor=None), "both")["items"]
        if task["return_id"] == rid
    )
    endpoint = "work/" + row["task_id"] + "/actions"
    work = dict(
        action="COMPLETE", owner_id=row["owner_id"], due_at=row["due_at"], version=1, reason="核对结果"
    )
    actor = "both"
    if transfer:
        work.update(owner_id="reviewer", due_at=utc(now() + timedelta(hours=1)))
        work["version"] = post(line, endpoint, dict(work, action="REASSIGN"), "both")["version"]
        actor = "reviewer"
    assert post(line, endpoint, work, actor, 409)["code"] == "ALLOCATION_PENDING"
    assert len(open_tasks(env, rid)) == 1
    assert balance(env, body) == (1, 1, 0)


def test_readiness_unrelated_work_stays_available(env, http):
    from datetime import timedelta

    line = env, http
    body, initial = case(line, "allocation-other")
    rid = body["return_id"]
    path = "returns/" + rid
    post(
        line,
        path + "/reviews",
        dict(
            action="REQUEST_INFO",
            case_version=1,
            eval_id=initial["latest_eval"]["eval_id"],
            reason="补证",
            evidence_ids=[],
        ),
    )
    task = open_tasks(env, rid)[0]
    result = receipt(version=2)
    post(line, path + "/outcomes", result, "adapter")
    work = dict(
        action="REASSIGN",
        owner_id="reviewer",
        due_at=utc(now() + timedelta(hours=1)),
        version=1,
        reason="核对结果",
    )
    endpoint = "work/" + str(task["task_id"]) + "/actions"
    version = post(line, endpoint, work, "both")["version"]
    assert (
        post(line, endpoint, dict(work, action="COMPLETE", version=version), "reviewer")["state"] == "DONE"
    )
    assert len(open_tasks(env, rid)) == 1
    assert balance(env, body) == (1, 1, 0)


def test_readiness_unconfirmed_fact_does_not_repeat_pending_event(env, http):
    line = env, http
    body, _ = case(line, "repeat-allocation")
    rid = body["return_id"]
    path = "returns/" + rid
    result = receipt()
    post(line, path + "/outcomes", result, "adapter")
    fact = dict(
        case_version=1,
        action="RECORD",
        code="ALLOCATION",
        reason="分摊",
        lines=body["lines"],
        source_ref=result["reference"],
        evidence_ids=[],
        fact_id=None,
    )
    post(line, path + "/facts", fact, "reviewer", 201)
    for _ in range(2):
        unchanged = post(line, path + "/outcomes", dict(result, case_version=2), "adapter")
        assert unchanged["version"] == 2
    assert len(open_tasks(env, rid)) == 1
    with env.app.state.db.transaction("DEMO") as c:
        assert (
            c.execute(
                "select count(*) n from outbox where resource_id=%s and event_type='AWAIT_ALLOCATION'",
                (rid,),
            ).fetchone()["n"]
            == 1
        )


def test_readiness_noncurrent_result_can_still_be_referred_for_review(env, http):
    line = env, http
    body, _ = case(line, "stale-allocation")
    rid = body["return_id"]
    path = "returns/" + rid + "/outcomes"
    current = receipt()
    post(line, path, current, "adapter")
    other = dict(receipt(), round_no=2)
    assert post(line, path, other, "adapter")["version"] == 1
    assert {row["reference"]: row["state"] for row in inbox(env, rid)} == {
        current["reference"]: "PENDING",
        other["reference"]: "REVIEW",
    }
    assert len(open_tasks(env, rid)) == 2

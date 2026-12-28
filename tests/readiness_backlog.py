"""Exercise settlement of pre-upgrade backlogs and impossible integer allocations."""

import pytest
from psycopg.types.json import Jsonb

from core import cases, uow
from tests.readiness_outcome import inbox, open_tasks, receipt
from tests.test_returns import balance, change
from tests.test_service import key
from tests.test_workflow24 import case, get, post


def test_readiness_single_piece_partial_cannot_create_stuck_allocation(env, http):
    line = env, http
    body, before = case(line, "single-piece-guard")
    rid = body["return_id"]
    path = "returns/" + rid
    out = receipt("PARTIAL")
    for _ in range(2):
        assert post(line, path + "/outcomes", out, "adapter", 409)["code"] == "ALLOCATION_CONFLICT"
    assert get(line, path) == before
    assert not inbox(env, rid) and not open_tasks(env, rid)
    assert balance(env, body) == (1, 1, 0)
    assert change(http, env, body, "CANCEL").status_code == 200


@pytest.mark.parametrize("code", ["PARTIAL", "REFUNDED", "FULFILLED"])
def test_readiness_reopened_no_reservation_cannot_start_allocation(env, http, code):
    line = env, http
    body, _ = case(line, "zero-reserved-" + code)
    rid = body["return_id"]
    path = "returns/" + rid
    original = receipt("NO_REFUND")
    post(line, path + "/outcomes", original, "adapter")
    data = dict(case_version=2, action="REOPEN", reason="复查", evidence_ids=[], tracking_numbers=[])
    before = post(line, path + "/amendments", data, "both")
    out = dict(receipt(code, 3), round_no=2)
    assert post(line, path + "/outcomes", out, "adapter", 409)["code"] == "ALLOCATION_CONFLICT"
    assert get(line, path) == before
    assert inbox(env, rid) == [dict(reference=original["reference"], state="APPLIED")]
    assert not open_tasks(env, rid) and balance(env, body) == (1, 0, 0)


@pytest.mark.parametrize("legacy", [1, 3])
def test_readiness_preupgrade_receipt_backlog_preserved_for_manual_review(env, http, legacy):
    line = env, http
    body, _ = case(line, "legacy-backlog-" + str(legacy))
    rid = body["return_id"]
    path = "returns/" + rid
    first = receipt()
    post(line, path + "/outcomes", first, "adapter")
    extra = [receipt() for _ in range(legacy)]
    with env.app.state.db.transaction("DEMO") as c:
        r = cases.case(c, rid)
        for item in extra:
            c.execute(
                """insert into outcome_inbox(tenant_id,source,reference,return_id,round_no,payload,state)
                 values ('DEMO','PLATFORM',%s,%s,1,%s,'PENDING')""",
                (item["reference"], rid, Jsonb(item)),
            )
            cases.notify(c, uow.Context("DEMO", "adapter", key()), r, "逐行核实履约数量")
    assert len(open_tasks(env, rid)) == legacy + 1
    selected = extra[-1]
    fact = dict(
        case_version=1,
        action="RECORD",
        code="ALLOCATION",
        reason="逐件核实",
        lines=body["lines"],
        source_ref=selected["reference"],
        evidence_ids=[],
        fact_id=None,
    )
    fid = post(line, path + "/facts", fact, "reviewer", 201)["fact_id"]
    post(line, path + "/facts", dict(fact, action="CONFIRM", case_version=2, fact_id=fid), "both", 201)
    closed = post(line, path + "/outcomes", dict(selected, case_version=3), "adapter")
    assert closed["status"] == "CLOSED" and closed["version"] == 4
    expected = {item["reference"]: "REVIEW" for item in [first, *extra]}
    expected[selected["reference"]] = "APPLIED"
    assert {row["reference"]: row["state"] for row in inbox(env, rid)} == expected
    tasks = open_tasks(env, rid)
    assert len(tasks) == legacy and all("复核" in t["reason"] for t in tasks)
    for item in [first, *extra]:
        assert post(line, path + "/outcomes", item, "adapter") == closed
        assert post(line, path + "/outcomes", dict(item, case_version=4), "adapter") == closed
    assert open_tasks(env, rid) == tasks
    assert balance(env, body) == (1, 0, 1)

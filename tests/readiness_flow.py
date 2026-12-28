"""Cross-entry settlement, custody, replay and evidence follow-up checks."""

from core.common import now, utc
from lab.replay import read
from tests.test_evidence_api import history as history
from tests.test_evidence_api import submit as historic
from tests.test_returns import balance, change
from tests.test_service import key
from tests.test_workflow24 import case, get, post


def pending(env, rid):
    with env.app.state.db.transaction("DEMO") as c:
        return c.execute(
            "select * from assignment where return_id=%s and state='OPEN' order by task_id", (rid,)
        ).fetchall()


def test_platform_cancel_after_receipt_routes_physical_ticket_once(history):
    env, h = history
    exchanges = read("02")["exchanges"]
    for idx in (1, 8):
        assert historic(history, exchanges[idx]["body"]).is_success
    receipt = exchanges[14]["body"]
    intake = post(history, "returns/R-01/receipts", receipt, "receiver", 201)
    event = key()
    for token in (event, event, key()):
        result = change(h, env, {"return_id": "R-01"}, "CANCEL", 2, event=token)
        assert result.status_code == 200, result.text
        assert result.json()["active_receipts"] == [intake["intake_id"]]
        assert result.json()["version"] == 3 and result.json()["status"] == "CANCELLED"
    tasks = pending(env, "R-01")
    assert len(tasks) == 1
    assert tasks[0]["reason"] == "撤销后实物处置"
    assert tasks[0]["local_ticket_id"] == receipt["local_ticket_id"]
    assert tasks[0]["owner_id"] and tasks[0]["due_at"]
    visible = post(history, "work/search", dict(state="OPEN", limit=100, cursor=None), "both")
    assert any(item["task_id"] == str(tasks[0]["task_id"]) for item in visible["items"])


def test_platform_cancel_can_finish_case_awaiting_evidence(env, http):
    line = env, http
    b, original = case(line, "waiting-cancellation")
    rid = b["return_id"]
    result = post(
        line,
        f"returns/{rid}/reviews",
        dict(
            action="REQUEST_INFO",
            eval_id=original["latest_eval"]["eval_id"],
            evidence_ids=[],
            reason="补拍",
            case_version=1,
        ),
    )
    assert result["status"] == "NEED_INFO" and len(pending(env, rid)) == 1
    assert change(http, env, b, "CANCEL", 1).status_code == 409
    cancelled = change(http, env, b, "CANCEL", 2)
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "CANCELLED"
    assert balance(env, b) == (1, 0, 0)
    assert not pending(env, rid)


def test_repeated_cancellation_preserves_later_result_review(env, http):
    line = env, http
    b, _ = case(line, "late-review")
    rid = b["return_id"]
    assert change(http, env, b, "CANCEL").status_code == 200
    post(
        line,
        f"returns/{rid}/outcomes",
        dict(
            case_version=2,
            source="PLATFORM",
            outcome_code="NO_REFUND",
            reference=key(),
            occurred_at=utc(now()),
            round_no=1,
        ),
        "adapter",
    )
    tasks = pending(env, rid)
    assert len(tasks) == 1
    assert change(http, env, b, "CANCEL", 2).status_code == 200
    assert pending(env, rid) == tasks
    assert balance(env, b) == (1, 0, 0)


def test_new_delivery_id_does_not_publish_another_cancel(env, http):
    b, _ = case((env, http), "retry-cancel")
    again = key()
    for event in (key(), again, again):
        assert change(http, env, b, "CANCEL", 1, event=event).status_code == 200
    assert change(http, env, b, "CANCEL", 2, event=again).status_code == 409
    with env.app.state.db.transaction("DEMO") as c:
        assert (
            c.execute(
                "select count(*) n from outbox where resource_id=%s and event_type='RETURN_CANCEL'",
                (b["return_id"],),
            ).fetchone()["n"]
            == 1
        )


def test_tracking_amendment_rejects_duplicate_parcels_without_version_change(env, http):
    line = env, http
    b, original = case(line, "duplicate-amend")
    path = "returns/" + b["return_id"]
    body = dict(
        case_version=1,
        action="REPLACE_TRACKING",
        reason="换单",
        evidence_ids=[],
        tracking_numbers=["IN-1", "IN-1"],
    )
    post(line, path + "/amendments", body, "both", 422)
    assert get(line, path) == original
    result = post(line, path + "/amendments", dict(body, tracking_numbers=["IN-1", "IN-2"]), "both")
    assert result["version"] == 2 and result["status"] == "WAIT_RETURN"

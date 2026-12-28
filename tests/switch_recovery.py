"""H07 recovery with restrictive changes and an unavailable original reviewer."""

from contextlib import contextmanager
from unittest.mock import patch

import pytest

from core.common import Problem
from pilot import switch_flight as flight
from pilot.persist_service import Repository, locked
from tests.continuity_flow import create, find, request
from tests.identity_floor import get, post
from tests.identity_gateway import amend
from tests.storage_service import action, capture, order, users
from tests.switch_flow import NEXT, STATE, WHY, act


@contextmanager
def isolated(home):
    with locked(home), Repository(home).live() as env, users(env) as (a, b, h, s):
        a.timeout = b.timeout = 120
        yield a, b, h, s


def fail_both(a, b):
    planned = act(a, get(a, STATE), "plan", target=NEXT, fault="service")
    with patch("pilot.switchboard._validate_after", side_effect=Problem(409, "SWITCH_PROBE")):
        blocked = act(b, planned, "apply", id=planned["pending"]["id"])
    assert blocked["isolated"]
    return blocked


def test_h07_replacement_reviewer_for_verified_empty_installation(tmp_path):
    with isolated(tmp_path) as (a, b, h, s), create(a, "standby7", "ADMIN") as standby:
        standby.timeout = 120
        blocked = fail_both(a, b)
        amend(a, "secondadmin", enabled=False)
        assert act(standby, blocked, "recover", 403)["code"] == "ACCOUNT_DENIED"
        point = action(a, "backup")["backups"][0]["id"]
        check = find(request(a, "inspect", point), point)
        assert not check["anchored"] and check["audit"] == 0 and not any(check["counts"].values())
        assert act(standby, blocked, "recover", 403)["code"] == "ACCOUNT_DENIED"
        request(standby, "review", point, run_id=check["run_id"], reason=WHY)
        released = act(standby, blocked, "recover")
        assert not released["isolated"] and not released["counts"]["audit"]
        order(h)


def test_h07_containment_preserves_freeze_and_receipt(tmp_path):
    with isolated(tmp_path) as (a, b, h, s), create(a, "safetyboss", "SUPERVISOR") as lead:
        order(h)
        item = capture(s, a)
        blocked = fail_both(a, b)
        url = "/v1/evidence/" + item["id"]
        hold = post(
            lead,
            url + "/holds",
            dict(
                expected_version=get(lead, url)["version"],
                action="HOLD",
                hold_id=None,
                reason=WHY,
                review_at="2099-01-01T00:00:00.000Z",
            ),
        )
        assert hold["frozen"]
        assert post(lead, url + "/holds", dict(action="RELEASE"), 409)["code"] == "SWITCH_ISOLATED"
        assert act(b, blocked, "recover", 409)["code"] == "SWITCH_REVIEW"
        point = action(a, "backup")["backups"][0]["id"]
        check = find(request(a, "inspect", point), point)
        assert not check["differences"] and check["anchored"] and check["counts"]["holds"] == 1
        request(b, "review", point, run_id=check["run_id"], reason=WHY)
        released = act(b, blocked, "recover")
        assert not released["isolated"] and released["counts"]["holds"] == 1
        assert released["counts"]["receipts"] == 1 and current_receipt(s) == item["receipt"]


def current_receipt(sender):
    return get(sender, "/lab/archive?station=ST-03")["rows"][0]["receipt"]


def test_h07_review_rejects_changed_missing_or_unrelated_jobs(tmp_path):
    with locked(tmp_path), Repository(tmp_path).live() as env:
        before = {"records": {"job": {"prior": "ok"}}, "counts": {"audit": 0}}
        for jobs in ({}, {"prior": "changed"}, {"prior": "ok", "unrelated": "new"}):
            with pytest.raises(Problem) as error:
                flight.review_jobs(env, before, {"rows": {"job": jobs}, "counts": {"audit": 1}})
            assert error.value.code == "SWITCH_CHANGED"

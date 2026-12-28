"""Safety interlocks independent of browser visibility and signed rollout lifecycle."""

from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest
from cryptography.exceptions import InvalidSignature

from core.common import Problem, now, utc
from pilot import switchboard as sw
from pilot.persist_service import Repository, locked
from pilot.switch_policy import enforce, suspended
from pilot.switch_runtime import defaults
from pilot.verify_report import verify
from tests.identity_floor import INITIAL, NEW, get, post
from tests.identity_gateway import identify
from tests.storage_service import order, users
from tests.switch_flow import NEXT, OP, STATE, WHY, act

SHIP = "ST-03"
RC = "RC-02"


@pytest.mark.parametrize(
    "scope,station,path,action,stop",
    [
        ("service", "", "/v1/orders/events", None, True),
        ("service", "", "/v1/returns", None, True),
        ("service", SHIP, "/v1/shifts", None, True),
        ("service", RC, "/edge/v1/scans/wait/accept", None, True),
        ("service", RC, "/lab/archive/ticket", None, False),
        ("service", SHIP, "/edge/v1/sessions/test/commands", "SEAL", False),
        ("service", "", "/v1/evidence/1/holds", "HOLD", False),
        (SHIP, SHIP, "/edge/v1/scans", None, True),
        (SHIP, RC, "/edge/v1/scans", None, False),
        (RC, SHIP, "/v1/shifts", None, False),
        (RC, RC, "/v1/shifts", None, True),
        (RC, RC, "/edge/v1/sessions/test/commands", "ABORT", False),
        ("assist", "", "/v2/returns/1/assist/photos", None, True),
        ("assist", "", "/v2/returns/1/assist/graph", None, True),
        ("assist", "", "/v2/returns/1/assist/confirm", None, False),
        ("assist", "", "/v2/returns/1/assist/withdraw", None, False),
        ("assist", "", "/v1/returns/1/reviews", "APPROVE", False),
        ("exports", "", "/v1/exports", None, True),
        ("exports", "", "/v1/exports/x/grants", None, True),
        ("exports", "", "/v1/exports/x/revocations", None, False),
        ("exports", "", "/appeal/actions", "REQUEST", True),
        ("exports", "", "/appeal/actions", "APPROVE", True),
        ("exports", "", "/appeal/actions", "BUILD", True),
        ("exports", "", "/appeal/actions", "SUBMIT", True),
        ("exports", "", "/appeal/grant", "RECONCILE", True),
        ("exports", "", "/appeal/actions", "RECONCILE", False),
        ("exports", "", "/appeal/actions", "REVOKE", False),
        ("exports", "", "/appeal/actions", "REJECT", False),
        ("exports", "", "/appeal/actions", "CORRECT", False),
    ],
)
def test_h07_manual_pause_only_blocks_affected_entrances(scope, station, path, action, stop):
    board = sw.initial()
    repo = SimpleNamespace(data=dict(switching=board))
    enforce(repo, station, path, "POST", action)
    board["paused"] = [scope]
    enforce(repo, station, path, "GET", action)
    if stop:
        with pytest.raises(Problem, match="SWITCH_PAUSED"):
            enforce(repo, station, path, "POST", action)
    else:
        enforce(repo, station, path, "POST", action)


@pytest.mark.parametrize(
    "blocked,method,path,action",
    [
        (True, "GET", "/v1/downloads/test", None),
        (True, "GET", "/v2/returns/x/assist/photos/x", None),
        (True, "POST", "/v1/returns", None),
        (True, "POST", "/v1/exports", None),
        (True, "POST", "/lab/archive/test", None),
        (True, "POST", "/appeal/actions", "SUBMIT"),
        (False, "POST", "/appeal/actions", "REVOKE"),
        (False, "GET", "/lab/archive", None),
        (False, "POST", "/edge/v1/sessions/1/commands", "SEAL"),
        (False, "POST", "/v1/evidence/1/holds", "HOLD"),
        (True, "POST", "/v1/evidence/1/holds", "RELEASE"),
    ],
)
def test_h07_crash_barrier_disallows_writes_and_distributions(blocked, method, path, action):
    board = sw.initial()
    board["journal"] = {"id": "unfinished"}
    repo = SimpleNamespace(data=dict(switching=board))
    if blocked:
        with pytest.raises(Problem, match="SWITCH_ISOLATED"):
            enforce(repo, SHIP, path, method, action)
    else:
        enforce(repo, SHIP, path, method, action)


@pytest.mark.parametrize("lane", ["workers", "assist", "exports"])
def test_h07_background_claims_drain_and_expire(lane):
    board = sw.initial()
    env = SimpleNamespace(repo=SimpleNamespace(data=dict(switching=board)))
    assert not suspended(env, lane)
    board["pending"] = dict(expires_at=utc(now() + timedelta(minutes=1)))
    assert suspended(env, lane)
    board["pending"]["expires_at"] = utc(now() - timedelta(seconds=1))
    assert not suspended(env, lane)
    board["paused"] = ["assist"]
    assert suspended(env, lane) == (lane == "assist")
    board["isolated"] = True
    assert suspended(env, lane)


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    root = tmp_path_factory.mktemp("rollout-access")
    with locked(root):
        repo = Repository(root)
        with repo.live() as env, users(env) as crew:
            yield (repo, *crew)


@pytest.mark.parametrize("op", sorted(sw.FIELDS))
def test_h07_ordinary_business_account_never_controls_versions(site, op):
    repo, a, b, h, s = site
    assert h.get(STATE).status_code == 403 and s.get(STATE).status_code == 403
    assert post(h, OP, dict(action=op, revision=0), 403)["code"] == "ACCOUNT_DENIED"


@pytest.mark.parametrize(
    "request_body",
    [
        {},
        dict(action=[]),
        dict(action="UNKNOWN"),
        dict(action="report", id="x"),
        dict(action="report", id=5, revision=0),
        dict(action="pause", scope="all", reason=WHY, revision=0),
        dict(action="resume", scope=SHIP, reason=WHY, revision=False),
        dict(action="plan", revision=0, target=NEXT, fault=[], reason=WHY),
        dict(action="plan", revision=0, target=NEXT, fault="none", reason=WHY, actor="other"),
        dict(action="rollback", revision=0, target=NEXT, reason=WHY),
        dict(action="pause", revision=0, scope="assist", reason="  "),
        dict(action="pause", revision=0, scope=SHIP, reason="a" * 201),
        dict(action="pause", revision=0, scope=SHIP, reason="a\nbbbb"),
    ],
)
def test_h07_strict_request_contract(site, request_body):
    repo, a, *_ = site
    assert post(a, OP, request_body, 422)["code"] in ("FIELDS", "REASON")
    assert not repo.data["switching"]["pending"]


@pytest.mark.parametrize(
    "target",
    [
        None,
        [],
        {},
        {"service": "v2"},
        dict(NEXT, extra="v2"),
        dict(NEXT, service="../v1"),
        dict(NEXT, service=2),
        dict(NEXT, service=None),
        dict(NEXT, service=["v1"]),
    ],
)
def test_h07_reject_unlisted_slots_or_versions(site, target):
    repo, a, *_ = site
    current = repo.data["switching"]
    assert act(a, current, "plan", 409, target=target, fault="none")["code"] == "SWITCH_TARGET"
    assert repo.data["switching"] == current


def test_h07_reject_stale_bodies_duplicates_and_unavailable_previous(site):
    repo, a, b, _, _ = site
    st = get(a, STATE)
    assert a.get(STATE + "?actor=secondadmin").status_code == 422
    assert act(b, st, "report", 409, id="absent")["code"] == "SWITCH_REPORT"
    assert act(b, st, "plan", 409, target=defaults(), fault="none")["code"] == "SWITCH_NO_CHANGE"
    assert act(a, st, "rollback", 409)["code"] == "SWITCH_PREVIOUS"
    paused = act(a, st, "pause", scope="assist")
    assert act(b, st, "resume", 409, scope="assist")["code"] == "SWITCH_STALE"
    assert act(b, paused, "pause", 409, scope="assist")["code"] == "SWITCH_NO_CHANGE"
    assert not act(a, paused, "resume", scope="assist")["paused"]


def test_h07_expired_approval_cannot_apply_or_keep_workers_paused(site, monkeypatch):
    repo, a, b, h, _ = site
    p = act(a, get(a, STATE), "plan", target=NEXT, fault="none")
    later = now() + timedelta(minutes=31)
    monkeypatch.setattr("pilot.switch_policy.now", lambda: later)
    assert act(b, p, "apply", 409, id=p["pending"]["id"])["code"] == "SWITCH_EXPIRED"
    assert not get(a, STATE)["pending"]
    assert not suspended(repo.env, "workers")


def test_h07_change_after_plan_invalidates_attempt_and_cancel_restores_intake(site):
    repo, a, b, h, s = site
    p = act(a, get(a, STATE), "plan", target=NEXT, fault="none")
    ident = p["pending"]["id"]
    assert act(b, p, "pause", 409, scope="assist")["code"] == "SWITCH_BUSY"
    assert act(b, p, "cancel", 409, id="foreign")["code"] == "SWITCH_STALE"
    assert post(h, "/v1/returns", {}, 409)["code"] == "SWITCH_PAUSED"
    with repo.env.freeze:
        repo.change()
    assert act(b, p, "apply", 409, id=ident)["code"] == "SWITCH_CHANGED"
    assert not act(a, p, "cancel", id=ident)["pending"]
    order(h)
    assert get(b, STATE)["counts"]["cases"] == 1


def test_h07_changed_administrator_cannot_proceed(site):
    repo, a, b, h, s = site
    p = act(a, get(a, STATE), "plan", target=NEXT, fault="none")
    identify(a, "password", dict(current=INITIAL, password=NEW))
    assert act(b, p, "apply", 409, id=p["pending"]["id"])["code"] == "SWITCH_CHANGED"
    assert not act(b, p, "cancel", id=p["pending"]["id"])["pending"]


def test_h07_fail_closed_then_recover_with_healthy_previous(tmp_path, monkeypatch):
    with locked(tmp_path):
        repo = Repository(tmp_path)
        with repo.live() as env, users(env) as (a, b, h, s):
            st = act(a, get(a, STATE), "plan", target=NEXT, fault="service")
            validate = sw._validate_after

            def broken(*args, **kwargs):
                raise Problem(409, "SWITCH_PROBE")

            with monkeypatch.context() as m:
                m.setattr(sw, "_validate_after", broken)
                bad = act(b, st, "apply", id=st["pending"]["id"])
            assert (
                sw._validate_after == validate and bad["isolated"] and bad["last"]["status"] == "ISOLATED"
            )
            assert post(h, "/v1/returns", {}, 409)["code"] == "SWITCH_ISOLATED"
            assert act(a, bad, "recover", 403)["code"] == "ACCOUNT_DENIED"
            packet = act(b, bad, "report", id=bad["last"]["id"])
            assert verify(packet, bad["fingerprint"])
            for key in [
                "after",
                "status",
                "actor",
                "target",
                "counts",
                "backup_id",
                "before_digest",
                "differences",
            ]:
                changed = deepcopy(packet)
                changed["report"][key] = None
                with pytest.raises((InvalidSignature, Problem)):
                    verify(changed, bad["fingerprint"])
            assert not act(b, bad, "recover")["isolated"]
            order(h)

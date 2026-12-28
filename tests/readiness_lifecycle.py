"""Time jumps and shutdown must not re-open sessions, approvals or worker claims."""

from datetime import timedelta
from threading import Event, current_thread
from threading import enumerate as live_threads
from types import ModuleType, SimpleNamespace

import pytest

from core.common import Problem, now, utc
from phase2 import runtime as dispatch
from phase3 import runtime as downstream
from pilot import accounts, switchboard
from tests.identity_accounts import denied, init


@pytest.mark.parametrize("elapsed", [accounts.IDLE, accounts.LIFETIME, -timedelta(seconds=10)])
def test_session_rejected_once_stays_expired_after_clock_correction(tmp_path, monkeypatch, elapsed):
    clock = now()
    monkeypatch.setattr(accounts, "now", lambda: clock)
    store = accounts.Accounts(tmp_path / "users.sqlite3")
    _, token = store.dispatch("setup", init(store))
    original = clock
    clock += elapsed
    denied("LOGIN_REQUIRED", store.principal, token, False)
    clock = original + timedelta(seconds=1)
    denied("LOGIN_REQUIRED", store.principal, token, False)
    assert store.directory()[0]["active_sessions"] == 0


def proposal(clock):
    return dict(
        id="request",
        at=utc(clock),
        expires_at=utc(clock + timedelta(minutes=30)),
        actor="requester",
        actor_revision=1,
        generation="a",
        epoch=8,
        digest="flow",
        backup_id="checkpoint",
        target={"service": "v2"},
        source="src",
        destination="dst",
    )


def repository(p):
    board = dict(switchboard.initial(), pending=p)
    return SimpleNamespace(
        data=dict(active="a", epoch=8, switching=board),
        save=lambda: None,
        get=lambda ident: {},
        verify=lambda b: None,
        eligible=lambda b: True,
        admin_valid=lambda who: True,
        env=object(),
    )


@pytest.mark.parametrize(("seconds", "invalid"), [(-1, True), (0, False), (1799, False), (1800, True)])
def test_change_plan_has_a_closed_lower_and_open_upper_time_boundary(monkeypatch, seconds, invalid):
    clock = now()
    p = proposal(clock)
    repo = repository(p)
    monkeypatch.setattr("pilot.switch_policy.now", lambda: clock + timedelta(seconds=seconds))
    assert switchboard._expire(repo) is invalid
    assert (repo.data["switching"]["pending"] is None) is invalid
    if invalid:
        assert repo.data["switching"]["events"][0]["action"] == "expired"


@pytest.mark.parametrize("change", ["clock", "owner"])
def test_recheck_window_and_requester_after_slow_preflight(monkeypatch, change):
    clock = now()
    p = proposal(clock)
    repo = repository(p)
    monkeypatch.setattr(switchboard, "now", lambda: clock)
    monkeypatch.setattr(switchboard, "_safe_rows", lambda *_: {"digest": "flow"})
    monkeypatch.setattr(switchboard.continuity, "load", lambda *_: None)
    monkeypatch.setattr(switchboard.continuity, "compare_restored", lambda *_: [])
    monkeypatch.setattr(switchboard, "_verify_current", lambda *_: (None, "src"))

    def during(*args):
        nonlocal clock
        if change == "clock":
            clock -= timedelta(minutes=2)
        else:
            repo.admin_valid = lambda who: who["username"] != "requester"
        return None, "dst"

    monkeypatch.setattr(switchboard, "_check", during)
    with pytest.raises(Problem) as exc:
        switchboard._before(repo, p, dict(username="reviewer", revision=1))
    assert exc.value.code == ("SWITCH_EXPIRED" if change == "clock" else "SWITCH_CHANGED")


@pytest.mark.parametrize("phase", [2, 3])
def test_shutdown_does_not_start_another_job_after_freeze(monkeypatch, phase):
    waited, stop = Event(), Event()
    calls = []

    class DelayedClock(Event):
        def set(self):
            super().set()
            stop.set()

    class Frozen:
        def __enter__(self):
            waited.set()
            assert stop.wait(8)

        def __exit__(self, *_):
            return None

    def claim(*_):
        calls.append(current_thread().name)

    engine = SimpleNamespace(expire=claim, dispatch=claim, failures=0)
    env = SimpleNamespace(assist=engine, freeze=Frozen())
    runner: ModuleType
    if phase == 2:
        runner = dispatch
        monkeypatch.delenv("P2_REDIS_URL", raising=False)
    else:
        from contextlib import nullcontext

        from phase3 import timeproof

        runner = downstream
        monkeypatch.setattr(downstream, "assistance", lambda _: nullcontext())
        monkeypatch.setattr(timeproof, "run_once", claim)
    monkeypatch.setattr(runner, "Event", DelayedClock)
    before = set(live_threads())
    with runner.running(env):
        assert waited.wait(5)
    assert not calls
    assert not [
        t
        for t in live_threads()
        if t not in before
        and t.name
        in {
            "timeout",
            "dispatch-OCR",
            "dispatch-COMPARE",
            "manual",
            "summary-24h",
            "timeproof",
            "shadow-evaluation",
        }
    ]
    assert engine.failures == 0
    if phase == 3:
        assert env.stamp_errors == 0

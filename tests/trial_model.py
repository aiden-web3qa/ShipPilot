"""H08 schedule, role and capacity invariants independent of host timing."""

from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from core.common import Problem, digest, utc
from pilot import trial
from pilot import trial_model as model
from tests.trial_flow import WHY, plan

AT = datetime.fromisoformat("2026-12-27T08:00:00+08:00")


def setup():
    roles = dict(lead="manage", peer="approve", sender1="shipping", backup8="shipping", service1="service")
    roster = {
        k: dict(username=k, permissions=[right], revision=1, expires_at=None) for k, right in roles.items()
    }
    data = plan(start=utc(AT), end=utc(AT + timedelta(hours=2)), reason=WHY)
    return data, roster


def create(**fields):
    data, roster = setup()
    return model.draft(data | fields, roster["lead"], roster, AT, "old")


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("start", "2026-12-27"),
        ("start", "2026-12-27T08:00:00"),
        ("end", None),
        ("start", False),
        ("end", "2026-02-30T08:00:00Z"),
        ("end", "9999-12-31T23:59:59-11:00"),
        ("end", utc(AT + timedelta(minutes=14, seconds=59))),
        ("end", utc(AT + timedelta(hours=12, seconds=1))),
        ("start", utc(AT - timedelta(minutes=16))),
        ("end", utc(AT)),
        ("station", None),
        ("station", ["ST-03"]),
        ("station", "WH2"),
        ("primary", None),
        ("primary", "lead"),
        ("backup", "sender1"),
        ("backup", "service1"),
        ("reviewers", ["service1", "service1"]),
        ("reviewers", ["sender1"]),
        ("reviewers", []),
        ("reviewers", "service1"),
        ("reviewers", [str(i) for i in range(11)]),
        ("reviewers", [None]),
        ("reviewers", [{}]),
        ("orders", ["O-2601", "O-2601"]),
        ("orders", ["O-2601 "]),
        ("orders", ["O-2601\nX"]),
        ("orders", [str(i) for i in range(101)]),
        ("minutes", True),
        ("minutes", 1.5),
        ("minutes", 121),
        ("minutes", 0),
        ("limit", 2),
        ("limit", 0),
        ("limit", True),
        ("reserve", -1),
        ("reserve", 81),
        ("reserve", "20"),
        ("reserve", False),
    ],
)
def test_h08_invalid_plan_cannot_enter_schedule(field, bad):
    with pytest.raises(Problem):
        create(**{field: bad})


@pytest.mark.parametrize("duration", [15, 120, 720])
def test_h08_duty_time_and_slot_boundaries(duration):
    start = AT + timedelta(days=7)
    b = create(
        start=start.isoformat(), end=(start + timedelta(minutes=duration)).isoformat(), minutes=1, reserve=0
    )
    b.update(status="ACTIVE")
    board = dict(batches=[b])
    assert trial._select(board, b["station"], utc(start - timedelta(milliseconds=1))) is None
    assert trial._select(board, b["station"], utc(start)) == b
    assert trial._select(board, b["station"], b["end"]) is None
    assert model.capacity(b, start, 0, 0)["capacity"] == duration
    assert model.capacity(b, start + timedelta(milliseconds=1), 0, 0)["capacity"] == duration - 1


@pytest.mark.parametrize(
    ("elapsed", "quota", "backlog", "expected"),
    [(0, 0, 1, 16), (58, 1, 1, 8), (119, 1, 3, 0), (121, 0, 0, 0), (-60, 0, 2, 16)],
)
def test_h08_capacity_conservative_minutes(elapsed, quota, backlog, expected):
    b = create()
    got = model.capacity(b, AT + timedelta(minutes=elapsed), quota, backlog)
    assert got == dict(used=quota, remaining=1 - quota, required=1 - quota + backlog, capacity=expected)


@pytest.mark.parametrize("key", ["station", "primary", "backup", "reviewers"])
def test_h08_conflict_only_for_committed_interval_and_team(key):
    prior = create()
    second = create()
    second.update(station="RC-02", primary="recv1", backup="recv2", reviewers=["risk8"])
    model.schedule(second, [prior])
    second[key] = prior[key]
    with pytest.raises(Problem, match="TRIAL_CONFLICT"):
        model.schedule(second, [prior])
    model.schedule(second, [dict(prior, status="CLOSED")])
    model.schedule(dict(second, start=prior["end"]), [prior])


@pytest.mark.parametrize("who", ["sender1", "backup8", "service1", "lead"])
@pytest.mark.parametrize("change", ["disabled", "revision", "expiring", "role"])
def test_h08_live_revalidation_blocks_stale_duties(who, change):
    b = create()
    _, r = setup()
    if change == "disabled":
        del r[who]
    if change == "revision":
        r[who]["revision"] += 1
    if change == "expiring":
        r[who]["expires_at"] = utc(AT + timedelta(minutes=30))
    if change == "role":
        r[who]["permissions"] = ["audit"]
    with pytest.raises(Problem):
        model.validate_team(b, r)
    if who == "sender1":
        model.validate_team(dict(b, operator="backup8"), r)


@pytest.mark.parametrize(
    "state,via_pause,via_hand",
    [
        ("PENDING", "", ""),
        ("ACTIVE", "", ""),
        ("HANDOVER", "", "ACTIVE"),
        ("PAUSED", "HANDOVER", "ACTIVE"),
        ("PAUSED", "ACTIVE", ""),
        ("APPROVED", "", ""),
    ],
)
def test_h08_restart_never_transfers_a_live_signin(state, via_pause, via_hand):
    batch = create()
    batch.update(
        status=state,
        before_pause=via_pause,
        before_hand=via_hand,
        operator="sender1",
        signed_in=utc(AT) if state not in ("PENDING", "APPROVED") else "",
    )
    board = dict(revision=2, batches=[batch], controlled=["ST-03"], events=[])
    repo = SimpleNamespace(
        env=SimpleNamespace(supervisor=SimpleNamespace()),
        data=dict(trials=board, active="old"),
        save=lambda: None,
    )
    trial.install(repo)
    item = repo.data["trials"]["batches"][0]
    assert not item["signed_in"]
    assert "ACTIVE" not in (item["status"], item["before_pause"], item["before_hand"])
    if state in ("PENDING", "APPROVED"):
        assert item == batch


def test_h08_replaced_generation_requires_new_approval():
    old = dict(create(), status="ACTIVE", signed_in=utc(AT))
    repo = SimpleNamespace(
        env=SimpleNamespace(supervisor=SimpleNamespace()),
        save=lambda: None,
        data=dict(active="new", trials=dict(batches=[old], revision=0, events=[], controlled=["ST-03"])),
    )
    trial.install(repo)
    b = repo.data["trials"]["batches"][0]
    assert b["status"] == "CANCELLED" and not b["signed_in"] and b["final"]["unavailable"]
    with pytest.raises(Problem, match="TRIAL_WINDOW"):
        trial.admission(repo, "ST-03", "sender1")


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("orders", ["private"]),
        ("orders_sha256", "missing"),
        ("reviewer", "other"),
        ("actor", "other"),
        ("reason", "与提交理由不一致"),
        ("approval", "与批准理由不一致"),
        ("head", "0" * 64),
    ],
)
def test_h08_report_compares_signed_summary_with_duty_history(key, value):
    b = create()
    board = dict(events=[], revision=0)
    model.record(board, b, "create", b["actor"], WHY, AT)
    b.update(status="APPROVED", approved=utc(AT), reviewer="peer", approval=WHY)
    model.record(board, b, "approve", "peer", WHY, AT)
    b.update(used=0, remaining=1, order_count=1, orders_sha256=digest(b.pop("orders")))
    doc = dict(
        board,
        batch=b,
        format=model.VERSION,
        simulated=True,
        production_open=False,
        field_signed=False,
        scope=["DEMO", "SHOP-A", "WH1"],
    )
    model.validate_report(doc)
    b[key] = value
    with pytest.raises(Problem):
        model.validate_report(doc)


def test_h08_atomic_state_on_disk_failure():
    def fail():
        raise OSError("disk full")

    repo = SimpleNamespace(save=fail, data={})
    before = trial._board(repo)
    with pytest.raises(OSError):
        trial._commit(repo, dict(before, revision=2))
    assert repo.data == {}
    repo.data["trials"] = deepcopy(before)
    with pytest.raises(OSError):
        trial._commit(repo, dict(before, revision=3))
    assert repo.data["trials"] == before

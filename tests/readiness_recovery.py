"""Recovery control records must reflect exactly the decisions the caller saw succeed."""

from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest

from core.common import Problem, now, utc
from pilot import persist_service as service
from pilot.persist_service import Repository

ONE = dict(username="owner1", revision=1, permissions=["accounts"])
TWO = dict(username="owner2", revision=1, permissions=["accounts"])
HTTP = SimpleNamespace(method="POST", url=SimpleNamespace(path="/storage/actions"))
POINT = "e" * 32


def body(action):
    return dict(action=action, id=POINT, reason="recovery rehearsal")


@pytest.fixture
def desk(tmp_path, monkeypatch):
    # Exercise the real state file, error handler and commit path, without a database process.
    repo = Repository(tmp_path)
    repo.env = SimpleNamespace(paused=False)
    fields = "orders cases evidence receipts holds audit head anchored"
    record = dict(
        id=POINT,
        epoch=0,
        generation="",
        drill={"consistent": True},
        checks=dict.fromkeys(fields.split(), 0),
        at=service.stamp(),
        bytes=1,
        verified_at=None,
        kind="auto",
    )
    repo.data["backups"] = [record]
    repo.save()
    monkeypatch.setattr(service, "idle", lambda _: None)
    monkeypatch.setattr(repo, "verify", lambda _: None)
    monkeypatch.setattr(repo, "admin_valid", lambda _: True)
    monkeypatch.setattr(repo, "backup", lambda *_: record)
    return repo


@pytest.mark.parametrize("operation", ["request", "approve", "cancel"])
def test_readiness_recovery_write_failure_cannot_commit_decision_through_error_log(
    desk, monkeypatch, operation
):
    if operation != "request":
        desk.decide(body("request"), ONE)
    if operation == "cancel":
        desk.decide(body("approve"), TWO)
    before = deepcopy(desk.data)
    paused = desk.env.paused
    replace = service.os.replace
    fail = True

    def interrupted(source, target):
        nonlocal fail
        if fail and target == desk.control:
            fail = False
            raise OSError("temporary volume failure")
        replace(source, target)

    monkeypatch.setattr(service.os, "replace", interrupted)
    with pytest.raises(Problem, match="RECOVERY_FAILED"):
        desk.http(HTTP, TWO, body(operation))
    assert not fail
    reopened = Repository(desk.home)
    assert reopened.data["pending"] == before["pending"] == desk.data["pending"]
    assert reopened.data["events"][0]["action"] == "failed"
    assert reopened.data["events"][1:] == before["events"] == desk.data["events"][1:]
    assert desk.env.paused is paused
    desk.http(HTTP, TWO, body(operation))
    assert Repository(desk.home).data["pending"] == desk.data["pending"]
    assert desk.env.paused is (operation == "approve")


@pytest.mark.parametrize("pending", [False, True])
def test_readiness_change_failure_rolls_back_in_memory_epoch_and_log(desk, pending, monkeypatch):
    if pending:
        desk.decide(body("request"), ONE)
    before = deepcopy(desk.data)

    def interrupted():
        raise OSError("failed update")

    with monkeypatch.context() as m:
        m.setattr(desk, "save", interrupted)
        with pytest.raises(OSError):
            desk.change()
    assert desk.data == before
    desk.event("another")
    assert Repository(desk.home).data["epoch"] == before["epoch"]
    assert desk.pending() == before["pending"]


@pytest.mark.parametrize("approved", [False, True])
def test_readiness_clock_reversal_cancels_recovery_before_stage(desk, monkeypatch, approved):
    desk.decide(body("request"), ONE)
    if approved:
        desk.decide(body("approve"), TWO)
    earlier = now() - timedelta(hours=1)
    monkeypatch.setattr(service, "now", lambda: earlier)
    assert desk.pending() is None
    assert not desk.env.paused
    assert desk.data["events"][0]["action"] == "expired"
    assert Repository(desk.home).data["pending"] is None


@pytest.mark.parametrize("stage", ["clock", "requester", "approver"])
def test_readiness_approval_rechecks_after_safety_snapshot(desk, monkeypatch, stage):
    desk.decide(body("request"), ONE)
    later = now() + timedelta(minutes=31)

    def delayed(*_):
        if stage == "clock":
            monkeypatch.setattr(service, "now", lambda: later)
        else:
            denied = ONE if stage == "requester" else TWO
            monkeypatch.setattr(desk, "admin_valid", lambda p: p["username"] != denied["username"])
        return desk.get(POINT)

    monkeypatch.setattr(desk, "backup", delayed)
    with pytest.raises(Problem, match="PENDING_CHANGE"):
        desk.decide(body("approve"), TWO)
    assert not desk.env.paused
    assert not (Repository(desk.home).data["pending"] or {}).get("approved")


@pytest.mark.parametrize(
    "offset,healthy,refresh", [(60, False, True), (0, True, False), (-10, True, True), (-15, False, True)]
)
def test_readiness_future_backup_is_neither_healthy_nor_recent(desk, monkeypatch, offset, healthy, refresh):
    desk.base.mkdir(parents=True)
    clock = now().replace(microsecond=0)
    monkeypatch.setattr(service, "now", lambda: clock)
    desk.data["last_auto"] = utc(clock + timedelta(minutes=offset))
    assert desk.state()["healthy"] is healthy
    assert desk.due() is refresh


@pytest.mark.parametrize("action", ["review", "resolve"])
def test_readiness_failed_reconciliation_never_authorizes_or_releases_protection(desk, monkeypatch, action):
    from core.common import digest
    from pilot import continuity, continuity_inventory

    rows = {"orders": {"o": {"status": "ok"}}}
    doc = dict(
        actor="owner1",
        actor_revision=1,
        run_id="r",
        incident_id="i",
        epoch=0,
        generation="",
        current=True,
        consistent=True,
        anchored=True,
        differences=[],
        replay={"unresolved": []},
        observed_sha256=digest(rows),
        review=dict(actor="owner2", revision=1) if action == "resolve" else None,
    )
    hazard = dict(id="i", stations=["ST-03"], items=[dict(kind="orders", id="o")])
    desk.get(POINT)["reconciliation"] = deepcopy(doc)
    desk.data["protection"] = hazard
    desk.save()
    monkeypatch.setattr(continuity, "idle", lambda _: None)
    monkeypatch.setattr(continuity, "crosscheck", lambda _: None)
    monkeypatch.setattr(continuity, "protect", lambda *_: None)
    monkeypatch.setattr(continuity, "load", lambda *_: rows)
    monkeypatch.setattr(continuity_inventory, "inventory", lambda _: rows)
    save = desk.save

    def interrupted():
        if desk.data["events"][0]["action"] == action:
            raise OSError("control unavailable")
        save()

    monkeypatch.setattr(desk, "save", interrupted)
    req = SimpleNamespace(method="POST", url=SimpleNamespace(path="/continuity/actions"))
    operation = dict(body(action), run_id="r")
    if action == "resolve":
        operation["incident_id"] = "i"
    with pytest.raises(Problem, match="RECOVERY_FAILED"):
        continuity.handle(desk, req, dict(TWO, roles=["ADMIN"]), operation)
    for repo in (desk, Repository(desk.home)):
        assert repo.data["events"][0]["action"] == "check_failed"
        assert repo.data["protection"] == hazard
        assert repo.get(POINT)["reconciliation"] == doc
        with pytest.raises(Problem, match="RECONCILIATION_HOLD"):
            continuity.enforce(repo, "ST-03", "/v1/shifts", "POST")

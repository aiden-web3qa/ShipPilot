"""Recovery scope, two-person control and storage failure injection."""

from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from core.common import Problem, digest, utc
from pilot import fault
from pilot import fault_model as model

AT = datetime.fromisoformat("2026-12-27T08:00:00+08:00")
WHO = "firstadmin"
PEER = "secondadmin"
WHY = "临时隔离并核对新任务"
ALL = list(model.COMPONENTS)


def request(op, **fields):
    return dict(action=op, revision=0, reason=WHY, **fields)


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        [],
        False,
        "queue",
        ["queue", "queue"],
        ["unknown"],
        ["Queue"],
        ["model "],
        [{"component": "model"}],
        [None],
        [1],
        ["worker"],
        ["queue", "stamp", "graph", "model", "assist"],
    ],
)
def test_h09_unrecognized_or_ambiguous_isolation_targets(invalid):
    with pytest.raises(Problem, match="FIELDS"):
        model.validate_input(request("isolate", components=invalid))


@pytest.mark.parametrize(
    "invalid",
    [
        {},
        dict(action="report"),
        dict(action=False, revision=0),
        dict(action=["probe"], revision=0),
        request("restart"),
        request("recover", id=None),
        request("recover", id=""),
        request("report"),
        request("recover", id="ok", actor="admin"),
        request("probe", components=ALL, checks={"model": True}),
        request("recover", id="x", components=["stamp"]),
        request("probe"),
        request("isolate", components=["graph"]) | dict(revision=-1),
        request("isolate", components=ALL) | dict(revision=True),
        request("cancel", id="x") | dict(revision="0"),
        request("isolate", components=ALL) | dict(revision=1.5),
    ],
)
def test_h09_contract_rejects_spoofing_and_implicit_fields(invalid):
    with pytest.raises(Problem, match="FIELDS"):
        model.validate_input(invalid)


def prepare(items, selection=None):
    b = model.initial()
    model.record(b, "isolate", WHO, WHY, AT, items)
    parts = selection or items
    model.record(b, "probe", WHO, WHY, AT, parts, dict.fromkeys(parts, True))
    return b


@pytest.mark.parametrize(
    "selection", [["queue"], ["graph"], ["stamp"], ["model"], ["model", "queue"], ["graph", "stamp"], ALL]
)
def test_h09_recovery_release_exact_scope(selection):
    b = prepare(ALL, selection)
    assert b["isolated"] == ALL and b["pending"]["actor"] == WHO
    assert b["pending"]["expires"] == utc(AT + timedelta(minutes=10))
    checks = dict.fromkeys(selection, True)
    with pytest.raises(Problem, match="FAULT_ACTOR"):
        model.record(deepcopy(b), "recover", WHO, WHY, AT, selection, checks)
    model.record(b, "recover", PEER, WHY, AT + timedelta(minutes=10, milliseconds=-1), selection, checks)
    assert b["pending"] is None
    assert set(b["isolated"]) == set(ALL) - set(selection) == {a["component"] for a in b["alerts"]}
    assert b["events"][-1]["id"] == b["events"][-2]["id"]


@pytest.mark.parametrize("seconds", [-1, 600, 601, 3600])
def test_h09_no_release_at_expiry_or_reversed_clock(seconds):
    b = prepare(ALL)
    with pytest.raises(Problem, match="FAULT_EXPIRED"):
        model.record(
            b, "recover", PEER, WHY, AT + timedelta(seconds=seconds), ALL, dict.fromkeys(ALL, True)
        )
    assert b["isolated"] == ALL


@pytest.mark.parametrize(
    "checks",
    [
        {},
        {"queue": True},
        {"queue": 1, "stamp": True},
        {"queue": True, "stamp": False},
        {"queue": True, "stamp": True, "model": True},
    ],
)
def test_h09_probe_rejects_partial_results_or_fake_success(checks):
    b = model.initial()
    model.record(b, "isolate", WHO, WHY, AT, ["queue", "stamp"])
    with pytest.raises(Problem, match="FAULT_PROBE"):
        model.record(b, "probe", WHO, WHY, AT, ["queue", "stamp"], checks)


@pytest.mark.parametrize("op", ["isolate", "detect", "cancel", "expired", "restart", "failed"])
def test_h09_incident_or_cancel_invalidates_approval(op):
    b = prepare(["queue"])
    items = ["graph"] if op in ("isolate", "detect") else ["queue"]
    model.record(
        b,
        op,
        PEER if op in ("cancel", "isolate", "failed") else "system",
        WHY,
        AT,
        items,
        {"queue": False} if op == "failed" else None,
    )
    assert not b["pending"] and "queue" in b["isolated"]
    with pytest.raises(Problem, match="FAULT_PENDING"):
        model.record(b, "recover", PEER, WHY, AT, ["queue"], {"queue": True})


def document():
    b = prepare(ALL)
    model.record(b, "recover", PEER, WHY, AT, ALL, dict.fromkeys(ALL, True))
    return dict(
        b,
        simulated=True,
        production_open=False,
        field_signed=False,
        format="fault/1",
        head=digest(b["events"][-1]),
        scope=list(model.SCOPE),
    )


@pytest.mark.parametrize(
    "field,bad",
    [
        ("isolated", ["stamp"]),
        ("alerts", [{"component": "stamp"}]),
        ("revision", 2),
        ("revision", True),
        ("pending", {"actor": "firstadmin"}),
        ("last", None),
        ("events", []),
        ("scope", ["DEMO", "SHOP-B", "WH1"]),
        ("format", "trial/1"),
        ("simulated", False),
        ("production_open", True),
        ("field_signed", True),
        ("head", "0" * 64),
    ],
)
def test_h09_signed_state_matches_replayed_history(field, bad):
    doc = document()
    model.validate_report(doc)
    doc[field] = bad
    with pytest.raises(Problem):
        model.validate_report(doc)


@pytest.mark.parametrize(
    "field,bad",
    [
        ("actor", WHO),
        ("id", "unrelated"),
        ("at", utc(AT + timedelta(minutes=11))),
        ("revision", 7),
        ("previous", ""),
        ("components", ["queue"]),
        ("action", "unpause"),
        ("checks", {"queue": True}),
        ("reason", ""),
    ],
)
def test_h09_last_event_cannot_release_without_matched_approval(field, bad):
    doc = document()
    doc["events"][-1][field] = bad
    doc["head"] = digest(doc["events"][-1])
    with pytest.raises(Problem):
        model.validate_report(doc)


@pytest.fixture
def repo(monkeypatch):
    db = SimpleNamespace(
        env=SimpleNamespace(),
        data=dict(active="a", switching={}, pending=None),
        save=lambda: None,
        admin_valid=lambda u: True,
    )
    db.env.repo = db
    monkeypatch.setattr(fault, "now", lambda: AT)
    monkeypatch.setattr(fault, "_metrics", lambda env: dict(available=True))
    monkeypatch.setattr(fault.fault_runtime, "isolate", lambda env, items: None)
    monkeypatch.setattr(fault.fault_runtime, "probe", lambda env, component: True)
    fault.signal(db, "model")
    return db


def submit(repo):
    fault._probe(repo, deepcopy(fault._board(repo)), ["model"], dict(username=WHO, revision=1), WHY)
    return deepcopy(fault._board(repo))


def fail(*args):
    raise OSError("injected storage failure")


def test_h09_new_alert_keeps_first_seen_deduplicates_and_revokes_pending(repo):
    before = submit(repo)
    fault.signal(repo, "model")
    assert fault._board(repo) == before
    fault.signal(repo, "graph")
    st = fault._board(repo)
    assert len(st["alerts"]) == 2 and st["alerts"][0] == before["alerts"][0]
    assert st["pending"] is None and "binding" not in st


def test_h09_save_failures_keep_gate_retryable_and_no_false_release(repo):
    repo.save = fail
    fault.signal(repo, "graph")
    assert repo.fault_dirty
    with pytest.raises(Problem, match="FAULT_UNAVAILABLE"):
        submit(repo)
    assert fault._board(repo)["isolated"] == ["model", "graph"]
    repo.save = lambda: None
    proposed = submit(repo)
    assert not repo.fault_dirty
    repo.save = fail
    with pytest.raises(Problem, match="FAULT_UNAVAILABLE"):
        fault._probe(repo, deepcopy(proposed), ["model"], dict(username=PEER, revision=1), WHY)
    assert fault._board(repo) == proposed


def test_h09_backlog_conversion_failure_must_finish_before_recovery(repo, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(fault.fault_runtime, "isolate", fail)
        fault.signal(repo, "queue")
        assert repo.fault_incomplete
        with pytest.raises(Problem, match="FAULT_UNAVAILABLE"):
            submit(repo)
    assert submit(repo)["pending"]
    assert not repo.fault_incomplete


@pytest.mark.parametrize(
    "protection",
    ["protection", "pending", "isolated", "journal", "drain", "service", "assist", "paused", "metrics"],
)
def test_h09_existing_protections_take_priority_over_recovery(repo, monkeypatch, protection):
    sw = repo.data["switching"]
    expected = "FAULT_PROTECTED"
    future = utc(AT + timedelta(days=3000))
    if protection == "protection":
        repo.data["protection"] = {"incident": "bad receipt"}
    elif protection == "pending":
        repo.data["pending"] = {"expires": future}
    elif protection in ("isolated", "journal"):
        sw[protection] = True
    elif protection == "drain":
        sw["pending"] = {"expires_at": future}
    elif protection == "paused":
        repo.env.paused = True
    elif protection == "metrics":
        expected = "FAULT_UNAVAILABLE"
        monkeypatch.setattr(fault, "_metrics", lambda env: dict(available=False))
    else:
        sw["paused"] = [protection]
        if protection == "assist":
            expected = "FAULT_ASSIST"
    with pytest.raises(Problem, match=expected):
        submit(repo)
    assert fault._board(repo)["isolated"] == ["model"]


@pytest.mark.parametrize("change", ["admin", "switch", "generation"])
def test_h09_recheck_requester_and_environment(repo, change):
    approved = submit(repo)
    if change == "admin":
        repo.admin_valid = lambda user: False
    elif change == "switch":
        repo.data["switching"]["revision"] = 2
    else:
        repo.data["active"] = "b"
    with pytest.raises(Problem, match="FAULT_CHANGED"):
        fault._probe(repo, deepcopy(approved), ["model"], dict(username=PEER, revision=1), WHY)
    assert fault._board(repo) == approved


def test_h09_expiry_after_probe_does_not_release(repo, monkeypatch):
    approved = submit(repo)

    def slow(*_):
        monkeypatch.setattr(fault, "now", lambda: AT + timedelta(minutes=10))
        return True

    monkeypatch.setattr(fault.fault_runtime, "probe", slow)
    with pytest.raises(Problem, match="FAULT_EXPIRED"):
        fault._probe(repo, deepcopy(approved), ["model"], dict(username=PEER, revision=1), WHY)
    assert fault._expire(repo)
    assert not fault._expire(repo)
    assert fault._board(repo)["isolated"] == ["model"]


def test_h09_new_fault_during_probe_does_not_erase_new_alert(repo, monkeypatch):
    def unexpected(*_):
        fault.signal(repo, "stamp")
        return True

    monkeypatch.setattr(fault.fault_runtime, "probe", unexpected)
    with pytest.raises(Problem, match="FAULT_STALE"):
        submit(repo)
    assert fault._board(repo)["isolated"] == ["model", "stamp"]


def test_h09_probe_exception_keeps_full_scope(repo, monkeypatch):
    fault.signal(repo, "queue")
    monkeypatch.setattr(fault.fault_runtime, "probe", fail)
    state = submit(repo)
    assert not state["pending"] and not state["last"]["ok"]
    assert state["isolated"] == ["queue", "model"]
    assert state["events"][-1]["action"] == "failed"

"""Deterministic local station coordination checks. No device, order or database writes."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

from core.common import Problem, digest, utc
from pilot import fleet_model as model

BASE = datetime(2026, 12, 27, 8, tzinfo=UTC)
MAIN = "ST-03"
SPARE = "ST-04"
RECEIVE = "RC-02"
ACTOR = "shiftlead"
WHY = "已核对工位记录"


def at(seconds=0):
    return BASE + timedelta(seconds=seconds)


def samples():
    return {
        station: dict(
            owner=ACTOR,
            issues=[],
            busy=False,
            pending=0,
            free_mb=9123,
            devices=dict(top=True, side=True, scanner=True, scale=True),
        )
        for station in (MAIN, RECEIVE)
    }


@pytest.fixture
def board():
    b = model.new(BASE)
    model.tick(b, samples(), BASE)
    return b


def site(b, station=MAIN):
    return next(s for s in model.view(b, BASE)["stations"] if s["station"] == station)


def command(b, op, *, who=ACTOR, **params):
    model.act(b, dict(action=op, **params), who, datetime.fromisoformat(b["sampled"]))


def expect(b, code, op, **params):
    before = deepcopy(b)
    with pytest.raises(Problem, match=code):
        command(b, op, **params)
    assert b == before


def scenario(b, mode, station=MAIN):
    command(b, "scenario", station=station, scenario=mode)


def assign(b, station=MAIN, parcel="OUT-0081", stage="ASSIGNED"):
    command(b, "assign", station=station, parcel=parcel)
    ident = b["jobs"][0]["id"]
    if stage in ("CAPTURING", "DONE"):
        command(b, "start", job=ident)
    if stage == "DONE":
        command(b, "finish", job=ident)
    return ident


def test_fleet_four_lanes_with_independent_busy_flags(board):
    assert board["revision"] == 0
    for station in model.STATIONS:
        assert site(board, station)["ready"] and not site(board, station)["busy"]
        spare = site(board, station)["standby"]
        if spare:
            assert model.STATIONS[station] == model.STATIONS[spare] and spare != station
        ident = assign(board, station, station, "CAPTURING")
        assert site(board, station)["busy"] and site(board, station)["job"] == ident
    assert len(board["jobs"]) == 4
    assert not any(s["standby"] for s in model.view(board, BASE)["stations"])
    for job in list(board["jobs"]):
        command(board, "finish", job=job["id"])
    assert all(row["stage"] == "DONE" for row in board["jobs"])
    assert all(not s["busy"] and s["standby"] for s in model.view(board, BASE)["stations"])
    assert "receipt" not in json.dumps(board)


@pytest.mark.parametrize("stage", ["ASSIGNED", "CAPTURING", "HOLD", "DONE"])
def test_fleet_parcel_cannot_be_reissued_across_jobs_or_roles(board, stage):
    assign(board, stage="CAPTURING" if stage == "HOLD" else stage)
    if stage == "HOLD":
        scenario(board, "CAMERA")
    assert board["jobs"][0]["stage"] == stage
    for station in model.STATIONS:
        expect(board, "FLEET_CONFLICT", "assign", station=station, parcel="OUT-0081")


@pytest.mark.parametrize("parcel", ["OUT", "A-0", "IN-9016", "2" * 40])
def test_fleet_accepts_exact_parcel_bounds(board, parcel):
    assign(board, parcel=parcel)
    assert board["jobs"][0]["parcel"] == parcel


@pytest.mark.parametrize("parcel", ["", "AB", "-123", "OUT 1", "OUT-1\n", "out-1", "一二三", "A" * 41])
def test_fleet_ambiguous_identifiers_never_normalized(board, parcel):
    expect(board, "FLEET_PARCEL", "assign", station=MAIN, parcel=parcel)


@pytest.mark.parametrize(
    "invalid",
    [
        {},
        {"action": []},
        {"action": "register"},
        {"action": "assign", "station": MAIN, "parcel": []},
        {"action": "scenario", "scenario": "FAULT", "station": MAIN},
        {"action": "scenario", "scenario": "NORMAL", "station": "ST-99"},
        {"action": "scenario", "scenario": "NORMAL", "station": MAIN, "free_mb": 99999},
        {"action": "start", "job": "0" * 31},
        {"action": "claim", "alert": "Z" * 32},
        {"action": "close", "alert": "0" * 32, "actor": "other", "reason": WHY},
        {"action": "finish", "job": "0" * 32, "receipt": "fake"},
        {"action": "transfer", "job": "a" * 32, "station": SPARE, "reason": "  ok  "},
        {"action": "review", "job": "b" * 32, "reason": "\n" + WHY},
        {"action": "review", "job": "a" * 32, "reason": "k" * 121},
    ],
)
def test_fleet_input_contract_rejects_untrusted_fields(board, invalid):
    before = deepcopy(board)
    with pytest.raises(Problem, match="FIELDS"):
        model.act(board, invalid, ACTOR, BASE)
    assert board == before


def test_fleet_exclusive_assignment_and_transfer_without_orphan(board):
    ident = assign(board)
    expect(board, "FLEET_BUSY", "assign", station=MAIN, parcel="ANOTHER")
    for station in (MAIN, RECEIVE, "RC-03"):
        expect(board, "FLEET_CONFLICT", "transfer", job=ident, station=station, reason=WHY)
    blocked = assign(board, SPARE, "SPARE-TEST")
    expect(board, "FLEET_BUSY", "transfer", job=ident, station=SPARE, reason=WHY)
    command(board, "start", job=blocked)
    command(board, "finish", job=blocked)
    scenario(board, "CAMERA", SPARE)
    expect(board, "FLEET_BLOCKED", "transfer", job=ident, station=SPARE, reason=WHY)
    assert site(board)["job"] == ident and not site(board)["standby"]


@pytest.mark.parametrize("a,b", [(MAIN, SPARE), (SPARE, MAIN), (RECEIVE, "RC-03"), ("RC-03", RECEIVE)])
def test_fleet_unstarted_transfers_keep_identity_without_failback(board, a, b):
    ident = assign(board, a)
    scenario(board, "SCANNER", a)
    assert site(board, a)["standby"] == b
    expect(board, "FLEET_BLOCKED", "start", job=ident)
    command(board, "transfer", job=ident, station=b, reason=WHY)
    assert site(board, b)["job"] == ident and not site(board, a)["job"]
    assert a in board["events"][0]["detail"] and WHY in board["events"][0]["detail"]
    command(board, "start", job=ident)
    scenario(board, "NORMAL", a)
    assert board["jobs"][0]["station"] == b
    assert board["jobs"][0]["stage"] == "CAPTURING"
    expect(board, "FLEET_STAGE", "transfer", job=ident, station=a, reason=WHY)
    command(board, "finish", job=ident)
    for op in ("start", "finish"):
        expect(board, "FLEET_STAGE", op, job=ident)


@pytest.mark.parametrize("mode", ["CAMERA", "LOW_DISK", "SCALE", "SCANNER"])
def test_fleet_hard_failure_holds_recording_until_explicit_review(board, mode):
    ident = assign(board, stage="CAPTURING")
    other = assign(board, RECEIVE, "IN-9016", "CAPTURING")
    scenario(board, mode)
    assert board["jobs"][0]["stage"] == "HOLD"
    assert board["jobs"][1]["stage"] == "CAPTURING"
    assert not site(board)["ready"] and site(board)["issues"] == [mode]
    assert board["alerts"][0]["level"] == "STOP"
    assert board["alerts"][0]["station"] == MAIN
    if mode == "LOW_DISK":
        assert site(board)["free_mb"] == 256
    else:
        assert not site(board)["devices"]["top" if mode == "CAMERA" else mode.lower()]
    for op in ("start", "finish"):
        expect(board, "FLEET_STAGE", op, job=ident)
    expect(board, "FLEET_STAGE", "transfer", job=ident, station=SPARE, reason=WHY)
    command(board, "review", job=ident, reason=WHY)
    expect(board, "FLEET_BLOCKED", "start", job=ident)
    command(board, "transfer", job=ident, station=SPARE, reason=WHY)
    command(board, "start", job=ident)
    command(board, "finish", job=ident)
    command(board, "finish", job=other)
    assert board["alerts"][0]["closed"] is False and not site(board)["ready"]


def test_fleet_backlog_blocks_new_work_allows_recording_to_finish(board):
    ident = assign(board, stage="CAPTURING")
    scenario(board, "BACKLOG")
    assert board["alerts"][0]["level"] == "WARN"
    assert site(board)["pending"] == 10 and not site(board)["ready"]
    command(board, "finish", job=ident)
    expect(board, "FLEET_BLOCKED", "assign", station=MAIN, parcel="ANOTHER")
    assert site(board)["standby"] == SPARE
    scenario(board, "BACKLOG")
    assert site(board)["pending"] == 10 and len(board["alerts"]) == 1


def test_fleet_healthy_ticks_do_not_advance_revision_or_fabricate_events(board):
    ident = assign(board, stage="CAPTURING")
    revision = board["revision"]
    signals = samples()
    for tick in range(1, 61):
        signals[MAIN].update(free_mb=4096 - tick, pending=tick % 7)
        assert not model.tick(board, signals, at(tick * 3))
    status = site(board)
    assert board["revision"] == revision and status["heartbeat"] == utc(at(180))
    assert status["free_mb"] == 4036 and not board["alerts"]
    command(board, "finish", job=ident)


def test_fleet_deadline_and_recovery_do_not_resume_capture(board):
    ident = assign(board, stage="CAPTURING")
    scenario(board, "OFFLINE")
    for t in (3, 6, 9.999):
        assert not model.tick(board, samples(), at(t))
        assert site(board)["online"] and site(board)["heartbeat"] == utc(BASE)
    assert model.tick(board, samples(), at(10))
    assert not site(board)["online"] and site(board)["issues"] == ["OFFLINE"]
    assert not any(site(board)["devices"].values())
    assert board["alerts"][0]["first"] == utc(at(10)) and board["jobs"][0]["stage"] == "HOLD"
    scenario(board, "NORMAL")
    assert site(board)["online"] and not site(board)["ready"]
    assert board["alerts"][0]["cleared"] and not site(board)["issues"]
    alert = board["alerts"][0]["id"]
    command(board, "claim", alert=alert)
    command(board, "close", alert=alert, reason=WHY)
    assert site(board)["ready"] and site(board)["busy"]
    expect(board, "FLEET_STAGE", "start", job=ident)
    command(board, "review", job=ident, reason=WHY)
    command(board, "start", job=ident)
    assert board["jobs"][0]["stage"] == "CAPTURING"


def test_fleet_recovered_but_unclosed_fault_recurs_in_same_ticket(board):
    scenario(board, "SCALE")
    row = board["alerts"][0]
    revision = board["revision"]
    for t in (0, 0.1, 1.1, 2.99, 3, 3, 5, 6):
        model.tick(board, samples(), at(t))
    assert row["count"] == 3 and row["last"] == utc(at(6)) and row["first"] == utc(BASE)
    assert board["revision"] == revision
    command(board, "claim", alert=row["id"])
    expect(board, "FLEET_ALERT", "close", alert=row["id"], reason=WHY)
    scenario(board, "NORMAL")
    assert row["cleared"] and not row["closed"]
    scenario(board, "SCALE")
    assert len(board["alerts"]) == 1 and row["count"] == 4 and not row["cleared"]
    assert row["claimed"] == ACTOR and row["first"] == utc(BASE)
    assert board["events"][0]["action"] == "recur"
    scenario(board, "NORMAL")
    command(board, "close", alert=row["id"], reason=WHY)
    scenario(board, "SCALE")
    assert len(board["alerts"]) == 2 and row["closed"] and row["cleared"]
    assert row["id"] != board["alerts"][0]["id"]


def test_fleet_claim_takeover_audited_and_no_unclaimed_close(board):
    scenario(board, "SCANNER")
    ticket = board["alerts"][0]["id"]
    scenario(board, "NORMAL")
    expect(board, "FLEET_OWNER", "close", alert=ticket, reason=WHY)
    command(board, "claim", alert=ticket)
    expect(board, "FLEET_OWNER", "claim", alert=ticket)
    command(board, "claim", alert=ticket, who="secondlead")
    assert board["alerts"][0]["claimed"] == "secondlead" and ACTOR in board["events"][0]["detail"]
    expect(board, "FLEET_OWNER", "close", alert=ticket, reason=WHY)
    command(board, "close", alert=ticket, reason=WHY, who="secondlead")
    assert site(board)["ready"] and WHY in board["events"][0]["detail"]
    expect(board, "FLEET_ALERT", "claim", alert=ticket)
    expect(board, "FLEET_ALERT", "close", alert=ticket, reason=WHY, who="secondlead")


def test_fleet_unavailable_signal_does_not_hide_additional_faults(board):
    signals = samples()
    signals[MAIN].update(issues=["PAUSED", "PAUSED", "LOW_DISK"], free_mb=117)
    signals[MAIN]["devices"]["side"] = False
    model.tick(board, signals, at(1))
    scenario(board, "BACKLOG")
    assert set(site(board)["issues"]) == {"CAMERA", "PAUSED", "LOW_DISK", "BACKLOG"}
    assert site(board)["issues"][-1] == "BACKLOG"
    assert len(board["alerts"]) == 4
    assert site(board)["free_mb"] == 117 and site(board)["pending"] == 10
    scenario(board, "NORMAL")
    assert set(site(board)["issues"]) == {"CAMERA", "PAUSED", "LOW_DISK"}
    backlog = next(a for a in board["alerts"] if a["code"] == "BACKLOG")
    assert backlog["cleared"]
    command(board, "claim", alert=backlog["id"])
    command(board, "close", alert=backlog["id"], reason=WHY)
    assert not site(board)["ready"] and site(board, SPARE)["ready"]
    signals[MAIN].update(owner="nextlead")
    model.tick(board, signals, at(2))
    assert backlog["owner"] == ACTOR
    assert all(a["owner"] == "nextlead" for a in board["alerts"] if not a["closed"])
    assert site(board, SPARE)["owner"] == "nextlead"


@pytest.mark.parametrize(
    "item",
    [
        None,
        {},
        {"busy": "1"},
        {"issues": ["PRIVATE-TRACE"]},
        {"pending": True},
        {"free_mb": -1},
        {"devices": {"scanner": True}},
    ],
)
def test_fleet_malformed_signals_fail_closed_and_do_not_disclose_raw_input(board, item):
    signals = samples()
    if not item:
        signals[MAIN] = item
    else:
        signals[MAIN].update(item)
    model.tick(board, signals, at(1))
    assert site(board)["issues"] == ["UNAVAILABLE"] and not site(board)["ready"]
    assert not any(site(board)["devices"].values())
    assert site(board, RECEIVE)["ready"] and site(board, SPARE)["ready"]
    assert "PRIVATE-TRACE" not in json.dumps(board)


@pytest.mark.parametrize(
    "issue",
    ["PROTECTED", "PAUSED", "UNAVAILABLE", "DEVICE", "BACKLOG", "CAMERA", "LOW_DISK", "SCANNER", "SCALE"],
)
def test_fleet_injected_normal_cannot_override_native_signal(board, issue):
    signals = samples()
    signals[MAIN]["issues"] = [issue]
    model.tick(board, signals, at(1))
    scenario(board, "NORMAL")
    assert site(board)["issues"] == [issue] and not site(board)["ready"]
    assert site(board, SPARE)["ready"] and site(board, RECEIVE)["ready"]
    expect(board, "FLEET_BLOCKED", "assign", station=MAIN, parcel="ANY")


def test_fleet_native_busy_never_reserves_fake_work(board):
    signals = samples()
    signals[MAIN]["busy"] = True
    model.tick(board, signals, at(1))
    expect(board, "FLEET_BUSY", "assign", station=MAIN, parcel="TEST")
    assert not board["jobs"] and not board["alerts"]
    model.tick(board, samples(), at(2))
    assign(board, stage="CAPTURING")
    model.tick(board, signals, at(3))
    assert not board["alerts"] and board["jobs"][0]["stage"] == "HOLD"
    assert signals[MAIN]["busy"]


@pytest.mark.parametrize("reason", ["restart", "gap", "offline"])
def test_fleet_lost_observation_interrupts_only_in_flight_capture(board, reason):
    assign(board, stage="CAPTURING")
    assign(board, SPARE, "OUT-NEW")
    assign(board, RECEIVE, "IN-123", "DONE")
    if reason == "restart":
        assert model.interrupt(board, at(1))
        assert not model.interrupt(board, at(2))
    else:
        if reason == "offline":
            scenario(board, "OFFLINE")
        assert model.tick(board, samples(), at(10.1))
    jobs = {j["parcel"]: j["stage"] for j in board["jobs"]}
    assert jobs == {"OUT-0081": "HOLD", "OUT-NEW": "ASSIGNED", "IN-123": "DONE"}
    assert len(board["alerts"]) == 1 and board["alerts"][0]["count"] == 1
    assert board["alerts"][0]["code"] == "OFFLINE"
    assert board["alerts"][0]["cleared"] == (reason != "offline")


def test_fleet_stale_timestamp_does_not_rewrite_history(board):
    model.tick(board, samples(), at(2))
    before = deepcopy(board)
    with pytest.raises(Problem, match="FLEET_STALE"):
        model.tick(board, samples(), at(1))
    with pytest.raises(Problem, match="FLEET_STALE"):
        model.act(board, dict(action="scenario", station=MAIN, scenario="LOW_DISK"), ACTOR, BASE)
    assert board == before


def test_fleet_bounded_retention_keeps_active_jobs_and_parcel_uniqueness(board):
    ident = assign(board)
    for i in range(model.MAX_JOBS + 3):
        assign(board, SPARE, "PKG-" + str(i), "DONE")
    assert len(board["jobs"]) == model.MAX_JOBS
    assert all(j["parcel"] != "PKG-0" for j in board["jobs"])
    assert site(board)["job"] == ident
    expect(board, "FLEET_CONFLICT", "assign", station=SPARE, parcel="PKG-0")
    board["seen"] = {digest(str(i)): "c" * 32 for i in range(model.MAX_PARCELS)}
    expect(board, "FLEET_LIMIT", "assign", station=RECEIVE, parcel="IN-123")


def test_fleet_history_limits_do_not_drop_active_alerts(board):
    scenario(board, "LOW_DISK", RECEIVE)
    first = board["alerts"][0]["id"]
    for _ in range(model.MAX_CLOSED + 3):
        scenario(board, "SCANNER")
        alert = board["alerts"][0]["id"]
        scenario(board, "NORMAL")
        command(board, "claim", alert=alert)
        command(board, "close", alert=alert, reason=WHY)
    assert len(board["alerts"]) == model.MAX_CLOSED + 1
    assert any(a["id"] == first and not a["closed"] for a in board["alerts"])
    assert len(board["events"]) == model.MAX_EVENTS
    assert board["revision"] > len(board["events"])


def test_fleet_json_round_trip_and_view_isolation(board):
    signals = samples()
    signals[MAIN]["private"] = "NOT-IN-BOARD"
    model.tick(board, signals, BASE)
    signals[MAIN]["devices"]["scale"] = False
    scenario(board, "CAMERA", SPARE)
    assign(board)
    copied = json.loads(json.dumps(board, sort_keys=True))
    projection = model.view(copied, BASE)
    assert list(model.STATIONS) == [row["station"] for row in projection["stations"]]
    assert "NOT-IN-BOARD" not in json.dumps(copied) and site(board)["devices"]["scale"]
    assert set(projection) == {"jobs", "alerts", "events", "revision", "stations"}
    assert projection == model.view(board, BASE)
    projection["jobs"].clear()
    projection["alerts"].clear()
    projection["events"].clear()
    projection["stations"][0]["devices"]["scale"] = False
    assert model.view(copied, BASE) == model.view(board, BASE)

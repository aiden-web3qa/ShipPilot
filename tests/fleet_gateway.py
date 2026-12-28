"""Boundary and durability tests of the WH1 monitor and optional real process link."""

import json
import sys
import threading
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from core.common import Problem, utc
from pilot import fleet, fleet_link, live
from pilot.live_service import Service
from tests.fleet_model import ACTOR, BASE, MAIN, RECEIVE, WHY, at, samples


@pytest.fixture
def repo(monkeypatch):
    current = SimpleNamespace(instant=BASE, signals=samples())
    monkeypatch.setattr(fleet, "now", lambda: current.instant)
    monkeypatch.setattr(fleet.fleet_signals, "collect", lambda r: json.loads(json.dumps(current.signals)))
    return SimpleNamespace(
        data={"active": "first"},
        env=SimpleNamespace(),
        clock=current,
        stopped=threading.Event(),
        save=lambda: None,
        fleet_timer=True,
    )


def call(repo, action=None, *, request=None, **args):
    data = {}
    if action:
        revision = repo.data["fleet"]["board"]["revision"]
        data = dict(action=action, revision=revision, id=uuid4().hex, **args)
    if request is not None:
        data = request
    req = SimpleNamespace(
        method="POST" if data else "GET",
        query_params={},
        url=SimpleNamespace(path="/fleet/actions" if data else "/fleet/state"),
    )
    return fleet.handle(repo, req, dict(username=ACTOR, permissions=["manage"]), data)


def open_job(repo, station=MAIN, parcel="TEST-01"):
    call(repo)
    assigned = call(repo, "assign", station=station, parcel=parcel)
    key = assigned["jobs"][0]["id"]
    call(repo, "start", job=key)
    return key


def status(seq=1, **kwargs):
    return (
        dict(
            at=utc(BASE),
            state="READY",
            boot=1,
            epoch=1,
            busy=False,
            hold=False,
            free_mb=5000,
            serial_simulated=True,
            camera_simulated=True,
            seq=seq,
        )
        | kwargs
    )


@pytest.fixture
def channel(repo, monkeypatch, tmp_path):
    repo.station_feed = tmp_path / "status"
    packet = status()
    monkeypatch.setattr(fleet_link, "read_status", lambda _: packet.copy())
    return packet


@pytest.mark.parametrize(
    "field,value",
    [
        ("id", "invalid"),
        ("id", False),
        ("revision", True),
        ("revision", -1),
        ("revision", 1.2),
        ("revision", 2**53),
        ("station", ["ST-03"]),
        ("action", "command"),
        ("action", {}),
        ("note", "new"),
        ("parcel", "X" * 121),
        ("parcel", "\n"),
        ("actor", "impersonate"),
        ("permissions", ["manage"]),
        ("feed", "c:/file"),
    ],
)
def test_fleet_reject_invalid_requests_without_starting_monitor(repo, field, value):
    req = dict(action="assign", id=uuid4().hex, revision=0, station=MAIN, parcel="ORDER-A")
    req[field] = value
    with pytest.raises(Problem, match="FIELDS"):
        call(repo, request=req)
    assert "fleet" not in repo.data


@pytest.mark.parametrize("guard", ["pending", "pause", "isolated", "protection", "service", "switch"])
def test_fleet_maintenance_read_only_and_recovery(repo, guard):
    call(repo)
    if guard == "pause":
        repo.env.paused = True
    elif guard == "pending":
        repo.data["pending"] = dict(expires=utc(at(10)))
    elif guard == "protection":
        repo.data["protection"] = {"id": "failure"}
    else:
        repo.data["switching"] = {
            "isolated": guard == "isolated",
            "paused": ["service"] if guard == "service" else [],
        }
        if guard == "switch":
            from core.common import now

            ts = now()
            repo.data["switching"]["pending"] = dict(
                at=utc(ts - timedelta(seconds=5)), expires_at=utc(ts + timedelta(minutes=10))
            )
    assert not call(repo)["writable"]
    with pytest.raises(Problem, match="FLEET_PROTECTED"):
        call(repo, "assign", station=MAIN, parcel="ORDER-A")
    assert not call(repo)["jobs"]
    repo.env.paused = False
    repo.data.pop("switching", None)
    repo.data.pop("protection", None)
    repo.clock.instant = at(11)
    assert call(repo)["writable"]


def test_fleet_recovery_switch_fences_old_commands_and_hides_archive(repo):
    call(repo)
    req = dict(action="assign", station=MAIN, parcel="ORDER-A", id=uuid4().hex, revision=0)
    active = call(repo, request=req)
    job = active["jobs"][0]["id"]
    for generation in ("second", "third", "fourth"):
        repo.data["active"] = generation
        state = call(repo)
        assert not state["jobs"] and not state["alerts"] and "archive" not in state
        assert state["revision"] > active["revision"]
        assert not repo.data["fleet"]["commands"]
        with pytest.raises(Problem, match="FLEET_STALE"):
            call(repo, request=req)
        with pytest.raises(Problem, match="FLEET_STAGE"):
            call(repo, "start", job=job)
    assert [a["generation"] for a in repo.data["fleet"]["archive"]] == ["third", "second"]


def test_fleet_command_save_failure_rolls_back_and_can_retry(repo):
    call(repo)

    def fail():
        raise OSError("private-path")

    repo.save = fail
    req = dict(id=uuid4().hex, revision=0, action="assign", station=MAIN, parcel="ORDER-B")
    with pytest.raises(Problem, match="FLEET_UNAVAILABLE"):
        call(repo, request=req)
    assert not call(repo)["jobs"] and not repo.data["fleet"]["commands"]
    repo.save = lambda: None
    assert not call(repo, request=req)["replayed"]
    assert call(repo, request=req)["replayed"]


def test_fleet_sensor_write_failure_prevents_false_finish(repo):
    key = open_job(repo)

    def fail():
        raise OSError()

    repo.save = fail
    repo.clock.signals[MAIN]["issues"] = ["CAMERA"]
    with pytest.raises(Problem, match="FLEET_UNAVAILABLE"):
        call(repo)
    repo.clock.signals = samples()
    repo.save = lambda: None
    snap = call(repo)
    assert snap["jobs"][0]["stage"] == "HOLD"
    with pytest.raises(Problem, match="FLEET_STAGE"):
        call(repo, "finish", job=key)


def test_fleet_slow_read_counts_towards_watchdog(repo, monkeypatch):
    key = open_job(repo)
    repo.clock.instant = at(5)

    def slow(_):
        repo.clock.instant = at(11)
        return samples()

    monkeypatch.setattr(fleet.fleet_signals, "collect", slow)
    with pytest.raises(Problem, match="FLEET_STALE"):
        call(repo, "finish", job=key)
    assert call(repo)["jobs"][0]["stage"] == "HOLD"


@pytest.mark.parametrize("changed", [{"boot": 2}, {"epoch": 9}])
def test_fleet_fast_reconnect_affects_only_linked_work(repo, channel, changed):
    one = open_job(repo)
    two = open_job(repo, RECEIVE, "BACK-012")
    channel.update(seq=2, **changed)
    snap = call(repo)
    assert {j["id"]: j["stage"] for j in snap["jobs"]} == {one: "HOLD", two: "CAPTURING"}
    assert {a["station"] for a in snap["alerts"]} == {MAIN}
    assert call(repo, "finish", job=two)["jobs"][0]["stage"] == "DONE"


@pytest.mark.parametrize("variant", [{"seq": 1}, {"boot": 9}, {"at": utc(at(-1)), "seq": 3}])
def test_fleet_refuses_status_reversal_and_same_seq_replacement(repo, channel, variant):
    channel["seq"] = 2
    a = call(repo)
    assert a["feed"] == call(repo)["feed"]
    channel.update(variant)
    b = call(repo)
    assert b["feed"]["state"] == "UNAVAILABLE" and b["stations"][0]["issues"] == ["UNAVAILABLE"]


@pytest.mark.parametrize(
    "fields,expected",
    [
        ({"state": "STALE"}, "UNAVAILABLE"),
        ({"state": "UNAVAILABLE"}, "UNAVAILABLE"),
        ({"state": "STOPPED"}, "DEVICE"),
        ({"state": "OFFLINE"}, "DEVICE"),
        ({"free_mb": 349}, "LOW_DISK"),
        ({"hold": True}, "PROTECTED"),
        ({"busy": True}, ""),
        ({"state": "PAUSED"}, ""),
        ({"state": "VERIFYING"}, ""),
    ],
)
def test_fleet_remote_stop_conditions(repo, channel, fields, expected):
    channel.update(fields)
    site = call(repo)["stations"][0]
    assert not site["ready"]
    if expected:
        assert expected in site["issues"]
    else:
        assert site["busy"]


@pytest.mark.parametrize("first_clear", [True, False])
def test_fleet_signal_loss_is_not_evidence_of_repair(repo, first_clear):
    repo.clock.signals[MAIN]["issues"] = ["CAMERA"]
    ticket = call(repo)["alerts"][0]["id"]
    call(repo, "claim", alert=ticket)
    if first_clear:
        repo.clock.signals = samples()
        assert call(repo)["alerts"][0]["cleared"]
    repo.clock.signals[MAIN]["issues"] = ["UNAVAILABLE"]
    rows = call(repo)["alerts"]
    assert not next(a for a in rows if a["id"] == ticket)["cleared"]
    with pytest.raises(Problem, match="FLEET_ALERT"):
        call(repo, "close", alert=ticket, reason=WHY)
    repo.clock.signals = samples()
    assert next(a for a in call(repo)["alerts"] if a["id"] == ticket)["cleared"]


def test_fleet_old_revision_refused_even_after_retry_window(repo, monkeypatch):
    monkeypatch.setattr(fleet, "RECEIPTS", 2)
    call(repo)
    req = dict(id=uuid4().hex, revision=0, action="assign", station=MAIN, parcel="ORDER-B")
    job = call(repo, request=req)["jobs"][0]["id"]
    call(repo, "start", job=job)
    call(repo, "finish", job=job)
    with pytest.raises(Problem, match="FLEET_STALE"):
        call(repo, request=req)
    assert len(call(repo)["jobs"]) == 1


def test_fleet_cli_explicit_link_reports_health_without_scanning(tmp_path, monkeypatch, repo):
    service_dir = tmp_path / "private"
    feed = tmp_path / "status"
    repo.station_feed = feed
    monkeypatch.setattr(fleet_link, "INTERVAL", 0.08)
    snapshots = []

    def operate(_):
        import time

        until = time.monotonic() + 15
        while time.monotonic() < until:
            if fleet_link.read_status(feed)["state"] == "READY":
                snapshots.append(call(repo))
                return "stop"
            time.sleep(0.04)
        pytest.fail("no status")

    monkeypatch.setattr("builtins.input", operate)
    monkeypatch.setattr(sys, "argv", ["live", "serve", "--home", str(service_dir), "--feed", str(feed)])
    assert live.main() == 0
    assert snapshots[0]["feed"]["state"] == "READY" and snapshots[0]["stations"][0]["ready"]
    assert call(repo)["feed"]["state"] == "STOPPED"
    doc = json.loads((service_dir / "summary.json").read_bytes())["report"]
    assert doc["attempts"] == 0 and doc["verified"] == 0 and not doc["production_open"]


def test_fleet_periodic_probe_does_not_interrupt_dispatch(tmp_path, monkeypatch):
    with Service(tmp_path / "station") as svc:
        view = svc.wait()
        monkeypatch.setattr(svc, "status", lambda: {**view, "probing": True})
        assert fleet_link._packet(svc, 1, False)["state"] == "READY"


@pytest.mark.parametrize("mode,relative", [("demo", False), ("verify", False), ("serve", True)])
def test_fleet_cli_forbids_mixed_feed_arguments(tmp_path, monkeypatch, mode, relative):
    folder = tmp_path / "no-capture"
    feed = Path("relative") if relative else folder / "inside"
    monkeypatch.setattr(sys, "argv", ["live", mode, "--home", str(folder), "--feed", str(feed)])
    assert live.main() == 2 and not folder.exists()

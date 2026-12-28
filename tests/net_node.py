"""Durable station journal, exact retries, heartbeat fencing and offline user actions."""

import json
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy

import pytest

from core.common import Problem, digest
from pilot import net_node as node
from pilot import net_store as hub

JOB = dict(id="f" * 32, parcel="BOX-001", stage="LEASED")
BASE = 1_820_000_000
DEVICE = dict(station="ST-03", device="a" * 32)


class Wire:
    def __init__(self):
        self.at = BASE
        self.sent = []
        self.replies: dict = {}
        self.drop = self.offline = False
        self.job: dict | None = JOB.copy()
        self.events = []
        self.identity = DEVICE.copy()

    def send(self, home, message):
        self.sent.append(deepcopy(message))
        if self.offline:
            raise Problem(503, "NET_OFFLINE")
        seq = message["seq"]
        if seq in self.replies:
            command, response = self.replies[seq]
            assert command == message
            return deepcopy(response)
        assert seq == len(self.replies) + 1
        event = message["event"]
        if event:
            assert self.job
            assert event["job"] == self.job["id"] and message["pending"] > 0
            self.events.append(event)
            if event["op"] == "start":
                assert self.job["stage"] == "LEASED" and event["proof"] is None
                self.job["stage"] = "CAPTURING"
            else:
                if event["op"] == "finish":
                    assert self.job["stage"] == "CAPTURING"
                    proof = event["proof"]
                    assert proof["sha256"] == digest(
                        dict(
                            format="net-sample/1",
                            **DEVICE,
                            job=event["job"],
                            parcel=JOB["parcel"],
                            at=event["at"],
                            weight_g=proof["weight_g"],
                            frames=proof["frames"],
                            simulated=True,
                        )
                    )
                else:
                    assert event["op"] == "release" and event["proof"] is None
                self.job = None
        data = dict(
            **self.identity,
            at=self.at,
            simulated=True,
            seq=seq,
            job=deepcopy(self.job),
            ack=event["id"] if event else None,
        )
        if event and event["op"] == "finish":
            data.update(receipt="e" * 32)
        self.replies[seq] = deepcopy(message), deepcopy(data)
        if self.drop:
            self.drop = False
            raise Problem(503, "NET_OFFLINE")
        return data


@pytest.fixture
def line(tmp_path, monkeypatch):
    home = tmp_path / "station"
    home.mkdir()
    wire = Wire()
    monkeypatch.setattr(node, "identity", lambda h: wire.identity)
    monkeypatch.setattr(node, "exchange", wire.send)
    monkeypatch.setattr(node, "clock", lambda: wire.at)
    return home, wire


def test_node_offline_two_actions_survive_restart_and_upload(line):
    home, wire = line
    with node.station(home) as n:
        assert n.status()["job"] is None
        assert n.sync()["job"] == JOB
        assert n.act("start")["job"]["stage"] == "CAPTURING"
        assert n.act("finish")["job"] is None
        assert not wire.events
    with node.station(home) as n:
        assert n.status()["pending"] == 2
        view = n.sync()
        assert not view["pending"] and not view["job"]
        assert [event["op"] for event in wire.events] == ["start", "finish"]
        assert [d["pending"] for d in wire.sent] == [0, 2, 1, 0]
        assert view["last_ack"]["op"] == "finish"
        assert view["last_ack"]["receipt"] == view["last_receipt"] == "e" * 32
        assert view["last_ack"]["proof"] == wire.events[-1]["proof"]
        n.sync()
        assert len(wire.events) == 2
    assert b"BOX-001" not in (home / "node.sqlite3").read_bytes()


@pytest.mark.parametrize("lost", ["heartbeat", "start", "finish", "release"])
def test_node_lost_response_retries_identical_request_on_disk(line, lost):
    home, wire = line
    with node.station(home) as n:
        n.sync()
        if lost != "heartbeat":
            n.act("start")
        if lost in ("finish", "release"):
            n.sync()
            n.act(lost)
        wire.drop = True
        with pytest.raises(Problem, match="NET_OFFLINE"):
            n.sync()
        retry = deepcopy(wire.sent[-1])
        if lost == "heartbeat":
            n.act("start")
        if lost in ("heartbeat", "start"):
            n.act("finish")
    with node.station(home) as n:
        result = n.sync()
        assert len([s for s in wire.sent if s == retry]) == 2
        assert result["job"] is None and result["pending"] == 0
        assert result["last_receipt"] == ("" if lost == "release" else "e" * 32)
        assert [e["op"] for e in wire.events] == ["start", "release" if lost == "release" else "finish"]


@pytest.mark.parametrize("op", ["start", "finish", "release"])
def test_node_cannot_operate_without_lease(line, op):
    with node.station(line[0]) as n, pytest.raises(Problem):
        n.act(op)


@pytest.mark.parametrize("dt", [-1, 86400, 86401, 100000])
def test_node_expired_lease_or_clock_rollback_prevents_start(line, dt):
    home, wire = line
    with node.station(home) as n:
        n.sync()
        wire.at += dt
        with pytest.raises(Problem):
            n.act("start")
        assert n.status()["pending"] == 0


def test_node_previously_started_work_can_be_sealed_after_day(line):
    home, wire = line
    with node.station(home) as n:
        n.sync()
        wire.at += 86399
        n.act("start")
        wire.at += 300
        assert n.act("finish")["pending"] == 2
        assert not n.sync()["pending"]


@pytest.mark.parametrize("health", ["SCANNER", "CAMERA", "SCALE", "LOW_DISK"])
def test_node_fault_blocks_new_capture_and_requires_explicit_release(line, health):
    home, wire = line
    with node.station(home) as n:
        n.sync()
        n.device(health)
        with pytest.raises(Problem):
            n.act("start")
        n.device("OK")
        n.act("start")
        assert n.device(health)["job"]["stage"] == "HOLD"
        n.sync()
        assert wire.sent[-1]["health"] == health
        assert n.device("OK")["job"]["stage"] == "HOLD"
        with pytest.raises(Problem):
            n.act("finish")
        n.act("release")
        assert n.sync()["job"] is None
        assert wire.events[-1]["op"] == "release"


def test_node_release_allows_later_reassignment_of_same_job(line):
    home, wire = line
    with node.station(home) as n:
        n.sync()
        n.act("release")
        n.sync()
        wire.job = JOB.copy()
        assert n.sync()["job"] == JOB
        n.act("start")
        n.act("finish")
        assert n.sync()["pending"] == 0


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("station", "RC-02"),
        ("device", "b" * 32),
        ("seq", True),
        ("seq", 0),
        ("seq", 2),
        ("at", 0),
        ("at", True),
        ("simulated", False),
        ("job", JOB | {"stage": "CAPTURING"}),
        ("job", JOB | {"parcel": "untrusted"}),
        ("job", JOB | {"id": "bad"}),
        ("job", []),
        ("ack", "a" * 32),
    ],
)
def test_node_bad_reply_never_creates_a_lease(line, monkeypatch, field, value):
    home, wire = line
    with node.station(home) as n:
        monkeypatch.setattr(node, "exchange", lambda h, data: wire.send(h, data) | {field: value})
        with pytest.raises(Problem):
            n.sync()
        assert n.status()["job"] is None
        monkeypatch.setattr(node, "exchange", wire.send)
        assert n.sync()["job"] == JOB


@pytest.mark.parametrize("err", ["NET_AUTH", "NET_TLS", "NET_SEQUENCE", "NET_BLOCKED"])
def test_node_invalid_credentials_block_offline_start_across_restart(line, monkeypatch, err):
    home, _wire = line

    def rejected(home, data):
        raise Problem(403, err)

    with node.station(home) as n:
        n.sync()
        monkeypatch.setattr(node, "exchange", rejected)
        with pytest.raises(Problem, match=err):
            n.sync()
    with node.station(home) as n, pytest.raises(Problem):
        n.act("start")


@pytest.mark.parametrize("field", ["ack", "job", "receipt"])
def test_node_missing_positive_ack_keeps_local_sample(line, monkeypatch, field):
    home, wire = line
    with node.station(home) as n:
        n.sync()
        n.act("start")
        n.sync()
        n.act("finish")
        monkeypatch.setattr(
            node, "exchange", lambda h, data: wire.send(h, data) | {field: JOB if field == "job" else None}
        )
        with pytest.raises(Problem):
            n.sync()
        assert n.status()["pending"] == 1
        monkeypatch.setattr(node, "exchange", wire.send)
        assert not n.sync()["pending"]


def test_node_concurrent_start_only_one_winner(line):
    home, _ = line
    with node.station(home) as n, ThreadPoolExecutor(max_workers=5) as pool:
        n.sync()

        def start(_):
            try:
                n.act("start")
                return True
            except Problem:
                return False

        assert sum(pool.map(start, range(10))) == n.status()["pending"] == 1


def test_node_station_directory_cannot_be_reused_for_new_device(line):
    home, wire = line
    with node.station(home) as n:
        n.sync()
    wire.identity.update(device="b" * 32)
    with pytest.raises(Problem), node.station(home):
        pytest.fail("identity changed")


def test_node_double_open_rejected(line):
    with node.station(line[0]), pytest.raises(RuntimeError), node.station(line[0]):
        pytest.fail("opened twice")


@pytest.mark.parametrize("part", ["node.key", "node.sqlite3"])
def test_node_missing_member_cannot_reset_the_journal(line, part):
    home, _ = line
    with node.station(home) as n:
        n.sync()
    (home / part).unlink()
    with pytest.raises(Problem), node.station(home):
        pytest.fail("reset")


def test_node_outbox_damage_is_not_an_ack(line):
    home, _ = line
    with node.station(home) as n:
        n.sync()
        n.act("start")
    with closing(sqlite3.connect(home / "node.sqlite3")) as db, db:
        db.execute("update journal set payload=x'ff'")
    with node.station(home) as n, pytest.raises(Problem):
        n.sync()


def test_node_interactive_disconnect_stop_and_once(line, monkeypatch, capsys):
    home, wire = line

    def cli(op):
        monkeypatch.setattr(sys, "argv", ["net_node", op, "--home", str(home)])
        result = node.main()
        return result, [json.loads(row) for row in capsys.readouterr().out.splitlines()]

    commands = iter(["disconnect", "start", "finish", "stop"])
    monkeypatch.setattr("builtins.input", lambda: next(commands))
    rc, replies = cli("run")
    assert rc == 0 and len(replies) == 5
    assert replies[-1]["pending"] == 2 and not wire.events
    assert cli("once")[1][-1]["pending"] == 0
    assert len(wire.events) == 2
    assert cli("status")[1][-1]["last_ack"]["op"] == "finish"
    assert cli("status")[1][-1]["last_receipt"] == "e" * 32
    assert cli("start")[0] != 0


def test_node_thread_auto_recover_after_loss(line, monkeypatch):
    home, wire = line
    monkeypatch.setattr(node, "INTERVAL", 0.05)
    with node.station(home) as n:
        n.sync()
        wire.offline = True
        with n.running():
            n.act("start")
            n.act("finish")
            wait(lambda: n.status()["error"] == "NET_OFFLINE")
            wire.offline = False
            wait(lambda: n.status()["pending"] == 0)
        assert len(wire.events) == 2


def wait(condition):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.05)
    pytest.fail("no heartbeat")


def test_node_unclean_interactive_shutdown_holds_capture(line):
    home, wire = line
    with node.station(home) as n:
        n.sync()
        with pytest.raises(RuntimeError), n.running():
            n.act("start")
            raise RuntimeError("crash")
    with node.station(home) as n:
        assert n.status()["job"]["stage"] == "HOLD"
        with pytest.raises(Problem):
            n.act("finish")
        n.act("release")
        n.sync()
        assert [e["op"] for e in wire.events] == ["start", "release"]


@pytest.mark.parametrize("station", ["ST-03", "ST-04", "RC-02", "RC-03"])
def test_node_server_accepts_delayed_seal_once_even_after_lost_receipt(line, monkeypatch, station):
    home, wire = line
    wire.identity["station"] = station
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        with db:
            hub.init(db)
            hub.bind(db, station, DEVICE["device"], BASE)

        def send(_home, body):
            with db:
                db.execute("begin immediate")
                result = hub.sync(db, station, DEVICE["device"], body, wire.at)
            if "receipt" in result and wire.drop:
                wire.drop = False
                raise Problem(503, "NET_OFFLINE")
            return result

        monkeypatch.setattr(node, "exchange", send)
        with node.station(home) as n:
            assert n.sync()["job"] is None
            with db:
                view = hub.state(db, BASE)
                command = dict(
                    action="assign",
                    id="1" * 32,
                    revision=view["revision"],
                    parcel="PACK-01",
                    station=station,
                )
                hub.action(db, "lead1", command, BASE)
            assert n.sync()["job"]["stage"] == "LEASED"
            wire.at += 86399
            n.act("start")
            wire.at += 120
            n.act("finish")
            wire.drop = True
            with pytest.raises(Problem, match="NET_OFFLINE"):
                n.sync()
            assert n.status()["pending"] == 1 and not n.status()["last_receipt"]
            with db:
                job = hub.state(db, wire.at)["jobs"][0]
            assert job["stage"] == "DONE" and job["receipt"]
        with node.station(home) as reopened:
            receipt = reopened.sync()
            assert not receipt["pending"] and receipt["last_receipt"] == job["receipt"]
            assert db.execute("select count(*) from net_upload").fetchone()[0] == 2
        with node.station(home) as reopened:
            assert reopened.status()["last_receipt"] == job["receipt"]


def test_node_failed_local_write_rolls_back_stage_and_journal(line, monkeypatch):
    home, wire = line
    with node.station(home) as n:
        current = n.sync()
        save = n._save

        def failed(db, state):
            save(db, state)
            raise sqlite3.OperationalError("disk full")

        monkeypatch.setattr(n, "_save", failed)
        with pytest.raises(sqlite3.OperationalError):
            n.act("start")
        assert n.status() == current
    with node.station(home) as reopened:
        reopened.act("start")
        reopened.sync()
        assert len(wire.events) == 1
    with closing(sqlite3.connect(home / "node.sqlite3")) as db:
        assert db.execute("select count(*) from journal").fetchone() == (1,)


def test_node_replayed_old_heartbeat_cannot_extend_offline_start(line, monkeypatch):
    home, wire = line
    with node.station(home) as n:
        n.sync()
        wire.at += 1
        wire.drop = True
        with pytest.raises(Problem, match="NET_OFFLINE"):
            n.sync()
        wire.at += 86400

        def replay_then_offline(home, data):
            if data["seq"] > len(wire.replies):
                raise Problem(503, "NET_OFFLINE")
            return wire.send(home, data)

        monkeypatch.setattr(node, "exchange", replay_then_offline)
        with pytest.raises(Problem, match="NET_OFFLINE"):
            n.sync()
        assert n.status()["last"] == BASE
        with pytest.raises(Problem, match="NET_EXPIRED"):
            n.act("start")

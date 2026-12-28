"""Use disposable identity and edge databases. No device access or live accounts."""

import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest

from core.common import Problem, now, utc
from edge import db
from edge.devices.control import CONFIG
from edge.runtime import transaction
from pilot import accounts, gate, rig, trial_lane, watch
from pilot.fleet_signals import collect

SHIP, INBOUND = "ST-03", "RC-02"


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "edge.sqlite3"
    db.migrate(path)
    with db.connect(path) as c:
        for name in ("runtime.sql", "evidence.sql"):
            c.executescript((db.SQL / name).read_text("utf8"))
        c.execute("insert into station_state values('DEMO','ST-03',1,1,'test','{}',null,'READY')")
    users = accounts.Accounts(tmp_path / "accounts.sqlite3")
    with closing(sqlite3.connect(users.path)) as c, c:
        for user, role in (
            ("chief", "SUPERVISOR"),
            ("second", "SUPERVISOR"),
            ("main01", "PACKER"),
            ("spare01", "PACKER"),
            ("review01", "RISK"),
        ):
            c.execute(
                "insert into accounts(username,display,salt,verifier,must_change) values(?, 'not-public', X'01', X'02', 0)",
                (user,),
            )
            c.execute("insert into membership values(?,?)", (user, role))
        c.execute("insert into sessions values(X'01','chief',1,'2001','2000')")
    checks = {
        station: dict(
            at=utc(now()),
            epoch=1,
            serials=serials.copy(),
            ports={k: i for i, k in enumerate(serials)},
            issues=[],
        )
        for station, serials in CONFIG["stations"].items()
    }
    env = SimpleNamespace(
        accounts=users,
        supervisor=SimpleNamespace(checks=checks, epoch=lambda _: 1, simulated_usage=10, offline=set()),
        root=tmp_path,
        edge=path,
        keys={},
        boot="boot",
        config_hash="config",
        local=SimpleNamespace(),
        pilot_paused=False,
    )
    gate.install(env)
    watch.install(env)
    rig.install(env)
    with transaction(path) as c:
        for station in (SHIP, INBOUND):
            shift, history = watch.load(c, station)
            shift["owner"] = "chief"
            watch.record(c, shift, history, "system", "ACCOUNT_CHANGE", {})
    return SimpleNamespace(env=env, data=dict(active="generation", pending=None))


def test_signals_real_tables_minimal_projection_and_no_writes(repo):
    env = repo.env
    with transaction(env.edge) as c:
        before = list(c.iterdump())
        result = collect(repo)
        assert before == list(c.iterdump())
    with closing(sqlite3.connect(env.accounts.path)) as c:
        assert c.execute("select count(*) from sessions").fetchone()[0] == 1
    assert result == {
        station: dict(
            owner="chief",
            issues=[],
            busy=False,
            pending=0,
            free_mb=9000,
            devices=dict.fromkeys(("top", "side", "scanner", "scale"), True),
        )
        for station in (SHIP, INBOUND)
    }
    for item in ("not-public", "SIM-01", "review01", "accounts.sqlite3", "config"):
        assert item not in json.dumps(result)


@pytest.mark.parametrize(
    "code,issue,down",
    [
        ("MISSING_MAIN", "CAMERA", {"top"}),
        ("MISSING_SIDE", "CAMERA", {"side"}),
        ("CAMERA_ID", "CAMERA", {"top", "side"}),
        ("ENCODER_FAILED", "CAMERA", {"top", "side"}),
        ("SCANNER", "SCANNER", {"scanner"}),
        ("SCALE_CALIBRATION", "SCALE", {"scale"}),
        ("RECOVERY_REQUIRED", "PROTECTED", set()),
        ("private-error", "DEVICE", set()),
    ],
)
def test_signals_issues_by_device(repo, code, issue, down):
    repo.env.supervisor.checks[SHIP]["issues"] = [code, code]
    result = collect(repo)
    assert result[SHIP]["issues"] == [issue]
    assert {d for d, ok in result[SHIP]["devices"].items() if not ok} == down
    assert result[INBOUND]["issues"] == []
    assert "private-error" not in str(result)


@pytest.mark.parametrize("corruption", ["epoch", "missing", "history", "gate"])
def test_signals_never_infer_good_from_unreadable_station(repo, corruption):
    if corruption == "epoch":
        repo.env.supervisor.checks[SHIP]["epoch"] = 0
    elif corruption == "missing":
        del repo.env.supervisor.checks[SHIP]
    else:
        with transaction(repo.env.edge) as c:
            if corruption == "history":
                c.execute("update shift_watch set head='private' where station=?", (SHIP,))
            else:
                c.execute("update pilot_state set body='bad' where station=?", (SHIP,))
    result = collect(repo)
    assert result[SHIP]["issues"] == ["UNAVAILABLE"] and not any(result[SHIP]["devices"].values())
    assert not result[INBOUND]["issues"] and "private" not in str(result)


def test_signals_device_identity_mismatch_and_station_offline(repo):
    check = repo.env.supervisor.checks[SHIP]
    check["serials"]["side"] = "private"
    del check["ports"]["scale"]
    repo.env.supervisor.offline.add(INBOUND)
    result = collect(repo)
    assert result[SHIP]["issues"] == ["CAMERA", "SCALE"]
    assert not result[SHIP]["devices"]["side"] and not result[SHIP]["devices"]["scale"]
    assert result[INBOUND]["issues"] == ["DEVICE"] and "private" not in str(result)


@pytest.mark.parametrize("load,issue", [(70, []), (85, ["LOW_DISK"]), (98, ["LOW_DISK"])])
def test_signals_disk_alerts_never_clean_previews(repo, load, issue):
    repo.env.supervisor.simulated_usage = load
    preview = repo.env.edge.parent / "previews/example.preview.jpg"
    preview.parent.mkdir()
    preview.write_bytes(b"must remain")
    data = collect(repo)
    assert all(s["issues"] == issue and s["free_mb"] == (100 - load) * 100 for s in data.values())
    assert preview.read_bytes() == b"must remain"


def test_signals_removed_manager_not_shown(repo):
    with closing(sqlite3.connect(repo.env.accounts.path)) as c, c:
        c.execute("update accounts set enabled=0 where username='chief'")
    assert all(item["owner"] == "second" for item in collect(repo).values())
    with transaction(repo.env.edge) as c:
        assert watch.load(c, SHIP)[0]["owner"] == "chief"
    with closing(sqlite3.connect(repo.env.accounts.path)) as c, c:
        c.execute("update accounts set must_change=1 where username='second'")
    assert all(item["owner"] == "" for item in collect(repo).values())


def test_signals_respect_current_duty_and_fallback_only_when_unassigned(repo):
    with transaction(repo.env.edge) as c:
        for st, owner in [(SHIP, "second"), (INBOUND, "lead")]:
            duty, history = watch.load(c, st)
            duty["owner"] = owner
            watch.record(c, duty, history, "chief", "ACCEPT", {})
    data = collect(repo)
    assert data[SHIP]["owner"] == "second" and data[INBOUND]["owner"] == "chief"


def test_signals_repeated_ports_do_not_pass_as_healthy(repo):
    ports = repo.env.supervisor.checks[SHIP]["ports"]
    ports["top"] = ports["side"]
    data = collect(repo)
    assert data[SHIP]["issues"] == ["CAMERA"]
    assert not data[SHIP]["devices"]["top"] and not data[SHIP]["devices"]["side"]


def test_signals_missing_directory_does_not_create_database(repo):
    path = repo.env.root / "new-path"
    repo.env.accounts.path = path
    assert all(item["issues"] == ["UNAVAILABLE"] for item in collect(repo).values())
    assert not path.exists()


def test_signals_waiting_for_operator_counts_as_busy_only_on_that_station(repo):
    with transaction(repo.env.edge) as c:
        c.execute(
            "insert into scan_inbox values('DEMO','scan','ST-03',1,'cmd','digest','WAITING',1,'{}',null)"
        )
    data = collect(repo)
    assert data[SHIP]["busy"] and not data[SHIP]["pending"]
    assert not data[INBOUND]["busy"] and not data[INBOUND]["issues"]


@pytest.mark.parametrize(
    "state,busy,pending,issues",
    [
        ("STARTING", True, 0, []),
        ("RECORDING", True, 0, []),
        ("CLOSING", True, 0, []),
        ("ABORTED", False, 0, []),
        ("SEALED", False, 1, ["BACKLOG"]),
        ("QUARANTINED", False, 0, ["BACKLOG"]),
    ],
)
def test_signals_observe_recording_and_unverified_material(repo, state, busy, pending, issues):
    with transaction(repo.env.edge) as c:
        c.execute(
            "insert into local_session values('DEMO','session','RC-02','secret','t','b',1,1,?)", (state,)
        )
        if state == "SEALED":
            # Even a transfer tagged VERIFIED needs a valid trusted receipt.
            c.execute(
                "insert into transfer(tenant,evidence_id,manifest_sha256,state,receipt_ref) values('DEMO','secret',?,'VERIFIED','r')",
                ("a" * 64,),
            )
    data = collect(repo)
    assert "secret" not in str(data)
    assert data[INBOUND]["busy"] is busy and data[INBOUND]["pending"] == pending
    assert data[INBOUND]["issues"] == issues and not data[SHIP]["issues"]


@pytest.mark.parametrize(
    "config,ship,inbound",
    [
        ({"protection": {"stations": [SHIP]}}, ["PROTECTED"], []),
        ({"switching": {"paused": [INBOUND]}}, [], ["PAUSED"]),
        ({"switching": {"paused": ["assist"]}}, [], []),
        ({"switching": {"paused": ["service"]}}, ["PAUSED"], ["PAUSED"]),
        ({"switching": {"journal": {"op": "recover"}}}, ["PROTECTED"], ["PROTECTED"]),
        ({"trials": {"controlled": [SHIP], "batches": []}}, ["PAUSED"], []),
    ],
)
def test_signals_scope_of_existing_controls(repo, config, ship, inbound):
    repo.data.update(config)
    data = collect(repo)
    assert data[SHIP]["issues"] == ship and data[INBOUND]["issues"] == inbound


def test_signals_duty_incident_and_handover(repo):
    with transaction(repo.env.edge) as c:
        for station in (SHIP, INBOUND):
            st, events = watch.load(c, station)
            if station == SHIP:
                st["handover"] = {"to": "second"}
            else:
                st["incident"] = {"kind": "CAMERA", "affected": ["secret"]}
            watch.record(c, st, events, "chief", "ALERT", {})
    data = collect(repo)
    assert data[SHIP]["issues"] == ["PAUSED"] and data[INBOUND]["issues"] == ["CAMERA", "PAUSED"]
    assert "secret" not in str(data)


@pytest.mark.parametrize(
    "mode,expected",
    [
        ("active", []),
        ("paused", ["PAUSED"]),
        ("expired", ["PAUSED"]),
        ("unsigned", ["PAUSED"]),
        ("quota", ["PAUSED"]),
        ("revised", ["PAUSED"]),
        ("unavailable", ["UNAVAILABLE"]),
    ],
)
def test_signals_h08_readiness_without_charging_or_approving(repo, monkeypatch, mode, expected):
    stamp = now()
    batch = dict(
        station=SHIP,
        id="batch",
        actor="chief",
        primary="main01",
        backup="spare01",
        reviewers=["review01"],
        operator="main01",
        reviewer="second",
        revisions={k: 1 for k in ("main01", "spare01", "review01", "chief", "second")},
        generation=repo.data["active"],
        start=utc(stamp - timedelta(hours=1)),
        end=utc(stamp + timedelta(hours=1)),
        limit=3,
        status="ACTIVE",
        signed_in=utc(stamp),
        reserve=0,
        minutes=5,
    )
    if mode == "revised":
        batch["revisions"]["main01"] = 9
    elif mode == "paused":
        batch["status"] = "PAUSED"
    elif mode == "expired":
        batch["end"] = utc(stamp)
    elif mode == "unsigned":
        batch["signed_in"] = ""

    def metrics(*args):
        if mode == "unavailable":
            raise Problem(409, "TRIAL_UNAVAILABLE")
        return dict(pending=0)

    monkeypatch.setattr(trial_lane, "metrics", metrics)
    if mode == "quota":
        monkeypatch.setattr(trial_lane, "usage", lambda *_: 3)
    repo.data["trials"] = dict(controlled=[SHIP], batches=[batch])
    original = deepcopy(repo.data)
    data = collect(repo)
    assert data[SHIP]["issues"] == expected and not data[INBOUND]["issues"]
    assert repo.data == original and "main01" not in str(data)

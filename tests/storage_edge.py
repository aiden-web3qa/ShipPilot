"""Durable station, signed recording and operator recovery checks with generated media."""

from contextlib import contextmanager

import httpx
import pytest

from core.common import Problem
from edge.runtime import transaction
from lab.server import serve
from pilot import appeal, handoff, persist_edge, watch
from pilot.persist_service import open_generation
from tests import appeal_flow as appeals
from tests import shift_watch as shifts
from tests import test_station as station
from tests import workbench_handoff as slips
from tests.test_pipeline import make_session, seed, submit
from tests.test_service import key

ST = "ST-03"
RC = "RC-02"


@contextmanager
def boot(root, *, fresh=False):
    with (
        open_generation(root, b"M" * 32, "test-station-local", fresh=fresh) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=45) as h,
    ):
        if fresh:
            seed(env, h)
        yield env, h


def test_durable_interrupted_capture_and_pending_scan(tmp_path):
    store = tmp_path / "模拟 录制"
    with boot(store, fresh=True) as (env, h):
        data = station.packet(h, env)
        sid = station.send(h, env, data).json()["session_id"]
        station.wait(h, env, sid)
        data.update(
            command_id=key(),
            scan_value="XX-291",
            station_version=station.station(h, env)["station_version"],
        )
        waiting = station.send(h, env, data).json()
        assert waiting["outcome"] == "WAITING"
        with pytest.raises(Problem, match="STATION_BUSY"):
            persist_edge.verify(env)
        prior = env.boot
    with boot(store) as line:
        env, h = line
        assert env.boot != prior
        state = persist_edge.verify(env)
        assert state["quarantined"] == state["incidents"] == 1
        assert state["sealed"] == state["waiting"] == 0
        with transaction(env.edge) as c:
            row = c.execute("select * from local_session where session_id=?", (sid,)).fetchone()
            assert row["state"] == "QUARANTINED" and row["boot_id"] == prior
            assert (
                c.execute("select state from scan_inbox where scan_id=?", (waiting["scan_id"],)).fetchone()[
                    0
                ]
                == "CANCELLED"
            )
            assert (
                c.execute("select count(*) from recovery_log where reason='WAITING_CANCELLED'").fetchone()[
                    0
                ]
                == 1
            )
            assert c.execute("select count(*) from interrupted_capture").fetchone()[0] == 1
            assert (
                c.execute("select count(*) from station_state where ticket_json is not null").fetchone()[0]
                == 0
            )
            incident = watch.load(c, ST)[0]["incident"]
            assert incident["affected"] == [row["evidence_id"]]
        assert shifts.get(line)["blocked"]
        shifts.act(line, "CLAIM")
        assert shifts.check(line)["incident"]["check"]["passed"]
    with boot(store) as line:
        env, h = line
        prior_incident = shifts.get(line)["incident"]
        assert prior_incident["id"] == incident["id"] and prior_incident["times"] == 1
        assert prior_incident["claimed"] is None and prior_incident["check"] is None
        shifts.act(line, "CLAIM")
        shifts.check(line)
        assert not shifts.act(line, "RESUME", who="both")["blocked"]
        assert persist_edge.verify(env)["quarantined"] == 1
    with boot(store) as line:
        assert not shifts.get(line)["blocked"]
        assert persist_edge.verify(line[0])["incidents"] == 0
        with transaction(line[0].edge) as c:
            path = c.execute(
                "select rel_path from local_asset where evidence_id=? order by seq limit 1",
                (row["evidence_id"],),
            ).fetchone()[0]
        residual = line[0].root / path
        assert residual.is_file()
        with residual.open("ab") as out:
            out.write(b"damaged")
        with pytest.raises(Problem, match="EDGE_QUARANTINE"):
            persist_edge.verify(line[0])


@pytest.fixture(scope="module")
def resumed(tmp_path_factory):
    store = tmp_path_factory.mktemp("storage-station")
    with boot(store, fresh=True) as line:
        env, h = line
        signed = make_session(env, h, label="SD-11")
        submit(env, h, signed)
        pending = make_session(env, h, station=RC, label="SD-12")
        hand = slips.action(line, "service", **slips.hand("R-01"))
        slips.action(line, "risk", action="RECEIVE", id=hand["id"])
        approved = appeals.approve(line)
        assert approved["status"] == "APPROVED"
        appeals.grant(line)
        appeals.approve(line, appeals.REFUND)
        ack = appeals.act(line, "SUBMIT", appeals.REFUND, scenario="NORMAL")
        summary = persist_edge.verify(env)
        assert summary["verified"] == summary["pending"] == summary["handoffs"] == 1
        assert summary["appeals"] == 2
        previous = env.boot
    with boot(store) as line:
        env, _ = line
        assert env.boot != previous
        assert persist_edge.verify(env) == summary
        yield line, signed, pending, hand["id"], ack


def test_durable_reopen_appeal_and_invalidate_permissions(resumed):
    line, _, _, _, ack = resumed
    assert appeals.get(line)["status"] == "REVOKED"
    now = appeals.get(line, appeals.REFUND)
    assert now["receipt"] == ack["receipt"]
    assert now["receiver_fingerprint"] == ack["receiver_fingerprint"]
    with appeal.database(line[0]) as db:
        assert db.execute("select count(*) from permit").fetchone()[0] == 0


def test_durable_reopen_handoff_and_chain(resumed):
    line, _, _, sid, _ = resumed
    with handoff.database(line[0]) as db:
        row = db.execute("select * from slip where id=?", (sid,)).fetchone()
        assert row["actor"] == "reviewer" and row["receiver"] == "inspector" and row["state"] == "RECEIVED"
        assert db.execute("select count(*) from slip_history where id=?", (sid,)).fetchone()[0] == 2


def test_durable_reopen_unfinished_transfer(resumed):
    (env, h), _, pending, _, _ = resumed
    submit(env, h, pending)
    state = persist_edge.verify(env)
    assert state["pending"] == 0 and state["verified"] == state["sealed"] == 2


@pytest.fixture
def restored_copy(resumed, tmp_path):
    """Use disposable snapshots so a failed assertion cannot poison the live fixture."""
    import shutil
    from copy import copy

    from pilot.persist_archive import snapshot

    source = resumed[0][0]
    clone = copy(source)
    clone.root = tmp_path
    clone.edge = tmp_path / "station.sqlite3"
    for name in persist_edge.VERSIONS:
        snapshot(source.root / f"{name}.sqlite3", tmp_path / f"{name}.sqlite3")
    shutil.copytree(source.root / "recordings", tmp_path / "recordings")
    return clone


@pytest.mark.parametrize("name", ("station", "appeal", "handoff"))
def test_edge_missing_store_does_not_seed(restored_copy, name):
    path = restored_copy.root / f"{name}.sqlite3"
    path.rename(path.with_suffix(".missing"))
    with pytest.raises(RuntimeError, match="EDGE_DATABASE_MISSING"):
        persist_edge.prepare(restored_copy)
    assert not path.exists()


@pytest.mark.parametrize(
    ("sql", "error"),
    [
        ("pragma user_version=99", "EDGE_SCHEMA_VERSION"),
        ("pragma user_version=11", "EDGE_SCHEMA_VERSION"),
        ("drop table storage_format", "EDGE_SCHEMA_MISSING"),
        ("update storage_format set installation='another device'", "EDGE_SCHEMA_DRIFT"),
        ("update storage_format set migrations='untrusted archive'", "EDGE_SCHEMA_DRIFT"),
        ("alter table shift_history add column extra integer", "EDGE_SCHEMA_DRIFT"),
        ("delete from rig_state where station='ST-03'", "EDGE_STATION_MISSING"),
        ("create table reader_extension(fault text)", "EDGE_SCHEMA_DRIFT"),
        ("insert into release_journal values(1,'1.2','SWITCHED','{}')", "EDGE_READER_MISSING"),
    ],
    ids=(
        "newer",
        "older",
        "ledger",
        "other-key",
        "migration",
        "ddl",
        "station",
        "reader-ddl",
        "reader-missing",
    ),
)
def test_edge_preflight_stops_before_schema_changes(restored_copy, sql, error):
    from edge.db import inspect_database

    with transaction(restored_copy.edge) as c:
        c.execute(sql)
    before = inspect_database(restored_copy.edge)
    with pytest.raises(RuntimeError, match=error):
        persist_edge.prepare(restored_copy)
    assert inspect_database(restored_copy.edge) == before


def test_edge_optional_reader_12_supported(restored_copy):
    with transaction(restored_copy.edge) as c:
        c.execute("create table reader_extension(version text, checked integer)")
        c.execute("insert into release_journal values(1,'1.2','SWITCHED','{}')")
    persist_edge.prepare(restored_copy)
    assert persist_edge.verify(restored_copy)["sealed"] == 2


def test_edge_media_bit_rot_is_not_a_valid_snapshot(restored_copy, resumed):
    with transaction(restored_copy.edge) as c:
        path = c.execute(
            "select rel_path from local_asset where evidence_id=? order by seq limit 1", (resumed[1],)
        ).fetchone()[0]
    image = restored_copy.root / path
    with image.open("r+b") as handle:
        b = handle.read(1)
        handle.seek(0)
        handle.write(bytes([b[0] ^ 1]))
    with pytest.raises(Problem, match="EDGE_ASSET_DAMAGED"):
        persist_edge.verify(restored_copy)


@pytest.mark.parametrize(
    ("kind", "error"),
    [
        ("signature", "INVALID_SIGNATURE"),
        ("missing", "EDGE_RECEIPT_MISSING"),
        ("target", "EDGE_RECEIPT_TARGET"),
        ("objects", "OBJECT_VERSION"),
        ("ticket", "EDGE_MANIFEST"),
        ("actor", "EDGE_MANIFEST"),
    ],
)
def test_edge_receipt_binding(restored_copy, resumed, kind, error):
    import json

    eid = resumed[1]
    with transaction(restored_copy.edge) as c:
        if kind == "signature":
            packet = json.loads(
                c.execute("select packet from trusted_receipt where evidence_id=?", (eid,)).fetchone()[0]
            )
            sig = packet["signature_b64"]
            packet["signature_b64"] = ("A" if sig[0] != "A" else "B") + sig[1:]
            c.execute("update trusted_receipt set packet=? where evidence_id=?", (json.dumps(packet), eid))
        elif kind == "missing":
            c.execute("delete from trusted_receipt where evidence_id=?", (eid,))
        elif kind == "target":
            c.execute("update transfer set receipt_ref='wrong' where evidence_id=?", (eid,))
        elif kind == "objects":
            c.execute("update trusted_receipt set objects='[]' where evidence_id=?", (eid,))
        elif kind == "ticket":
            c.execute("update session_meta set data=json_set(data,'$.scan.local_ticket_id','wrong')")
        else:
            c.execute("update session_meta set data=json_set(data,'$.actor','wrong')")
    with pytest.raises(Problem, match=error):
        persist_edge.verify(restored_copy)


@pytest.mark.parametrize(
    ("sql", "error"),
    [
        ("delete from receipt", "RECEIPT_INVALID"),
        ("update artifact set payload=x'00' where name='submission.zip'", "FILE_CHANGED"),
        ("delete from event where seq=1", "APPEAL_CHAIN"),
        ("insert into artifact values('unmatched','extra',x'01')", "APPEAL_CHAIN"),
    ],
    ids=("receipt", "media", "history", "extra"),
)
def test_edge_appeal_artifact_index(restored_copy, sql, error):
    with appeal.database(restored_copy) as db:
        db.execute(sql)
    with pytest.raises(Problem, match=error):
        persist_edge.verify(restored_copy)


@pytest.mark.parametrize(
    "sql",
    [
        "update slip set receiver='reassigned'",
        "delete from slip_history where seq=1",
        "update slip_history set sha='altered' where seq=2",
    ],
    ids=("receiver", "lost-sender", "ack-hash"),
)
def test_edge_handoff_history_must_match(restored_copy, sql):
    with handoff.database(restored_copy) as db:
        db.execute(sql)
    with pytest.raises(Problem, match="SLIP_CHAIN"):
        persist_edge.verify(restored_copy)


@pytest.mark.parametrize("script", list(persist_edge.SCRIPTS))
def test_edge_checks_sql_before_first_run(tmp_path, monkeypatch, script):
    import shutil
    from types import SimpleNamespace

    sql = tmp_path / "sql"
    shutil.copytree(persist_edge.SQL, sql)
    with (sql / script).open("a", encoding="utf8") as f:
        f.write("-- unexpected edit\n")
    monkeypatch.setattr(persist_edge, "SQL", sql)
    env = SimpleNamespace(root=tmp_path, durable_key=SimpleNamespace(fresh=True))
    with pytest.raises(RuntimeError, match="EDGE_MIGRATION_CHANGED"):
        persist_edge.prepare(env)
    assert not (tmp_path / "station.sqlite3").exists()


def test_edge_upgrade_keeps_original_queue_and_repeatable(tmp_path):
    import json
    from hashlib import sha256

    from edge.db import inspect_database, migrate

    db = tmp_path / "station.sqlite3"
    migrate(db, 11)
    raw = tmp_path / "weighing.json"
    raw.write_bytes(b'{"grams":818}')
    fp = sha256(raw.read_bytes()).hexdigest()
    with transaction(db) as c:
        c.execute("insert into local_session values ('DEMO','old','ST-03','e','a','old',1,1,'SEALED')")
        c.execute(
            "insert into local_asset values('DEMO','e','first',1,?,?,?,'HASHED')",
            (raw.name, raw.stat().st_size, fp),
        )
        c.execute(
            "insert into transfer(tenant,evidence_id,manifest_sha256,state) values('DEMO','e',?,'HASHED')",
            (fp,),
        )
    before = inspect_database(db)
    backup = migrate(db)
    assert before["version"] == 11 and before["backlog"] == 1
    assert inspect_database(backup) == before
    assert json.loads(backup.with_suffix(".json").read_text("utf8"))["files"] == before["files"]
    assert inspect_database(db) == {**before, "version": 12}
    assert migrate(db) is None and len(list(tmp_path.glob("*.bak"))) == 1


def test_edge_shutdown_revokes_batch_and_device_approval(tmp_path, monkeypatch):
    from pilot import gate
    from tests import pilot_admission as batch
    from tests import rig_gate as devices

    def ready(*args):
        return {
            name: dict(passed=True, simulated=True, metrics={}, summary="simulated") for name in gate.NAMES
        }

    monkeypatch.setattr(gate, "run_checks", ready)
    with boot(tmp_path, fresh=True) as line:
        batch.approve(line, limit=2)
        devices.approved(line, site=ST)
        persist_edge.verify(line[0])
    with boot(tmp_path) as line:
        assert batch.state(line)["mode"] == "STOPPED"
        assert devices.get(line)["mode"] == "STOPPED"
        assert batch.shop_toggle(line, False).is_success
    with boot(tmp_path) as line:
        assert line[0].pilot_paused
        assert devices.get(line)["shop_paused"]
        assert batch.shop_toggle(line, True).is_success
        assert batch.state(line)["mode"] == "STOPPED"
        assert devices.get(line)["mode"] == "STOPPED"

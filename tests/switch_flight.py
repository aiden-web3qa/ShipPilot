"""H07. Verify in-flight work under a real local write barrier, in a temporary installation."""

import json
import sqlite3
import time
from contextlib import closing
from copy import deepcopy
from uuid import uuid4

import httpx
import psycopg
import pytest

from core.common import digest
from lab.server import serve
from pilot import switch_flight as flight
from pilot.persist_service import Repository, locked, open_generation
from tests.appeal_flow import act, approve
from tests.identity_floor import SHIP, command, get, issue, post, recording
from tests.storage_service import order, users
from tests.test_service import key


def take(env):
    with env.freeze:
        return flight.snapshot(env)


def test_h07_flight_live_seal_restart_upload_and_history(tmp_path):
    with locked(tmp_path):
        with Repository(tmp_path).live() as env, users(env) as (admin, _, client, sender):
            order(client)
            start = take(env)
            assert not start["blockers"], start["blockers"]
            assert start["counts"]["orders"] == start["counts"]["cases"] == 1
            assert [item["station"] for item in start["stations"]] == ["ST-03", "RC-02"]
            tid = issue(sender)["shift_ticket_id"]
            sid = recording(sender, tid, "H07-FLIGHT-PRIVATE")
            busy = take(env)
            assert busy["blockers"] == ["STATION_BUSY"]
            assert busy["stations"][0]["recording"] == busy["counts"]["recording"] == 1
            assert busy["stations"][1]["recording"] == 0
            tare = dict(packaging_g=180, ice_g=300, other_tare_g=0)
            post(sender, f"/lab/device?station={SHIP}&sid={sid}&action=standard", tare)
            command(sender, sid, tid, "SET_TARE", **tare, tare_record_id=key())
            time.sleep(0.25)
            command(sender, sid, tid, "SEAL", weight_version=2, seal_ref="SEAL-01")
            archived = get(sender, "/lab/archive?station=" + SHIP)["rows"][0]
            assert not archived["verified"]
            pending = take(env)
            assert not pending["blockers"], pending["blockers"]
            assert pending["counts"]["pending"] == pending["counts"]["sealed"] == 1
            assert pending["counts"]["recording"] == pending["counts"]["verified"] == 0
            assert all(
                v not in json.dumps(pending)
                for v in (
                    "OUT-0081",
                    "H07-FLIGHT-PRIVATE",
                    "sender1",
                    archived["id"],
                    env.session,
                    tid,
                    sid,
                )
            )
            assert pending == json.loads(json.dumps(pending))
            assert not flight.compare(pending, take(env))
            boot = env.boot
        with Repository(tmp_path).live() as env, users(env) as (_, _, _, sender):
            assert env.boot != boot
            reopened = take(env)
            assert not reopened["blockers"]
            assert flight.compare(pending, reopened) == []
            post(sender, "/lab/archive/" + archived["id"] + "?station=" + SHIP, {})
            final = take(env)
            assert not final["blockers"], final["blockers"]
            assert final["counts"]["verified"] == final["counts"]["receipts"] == 1
            assert final["counts"]["pending"] == final["counts"]["unverified"] == 0
            changes = flight.compare(reopened, final)
            assert any(
                c["kind"] == "edge" and c["issue"] == "CHANGED" and c["station"] == SHIP for c in changes
            )
            assert any(c["kind"] == "receipts" and c["issue"] == "EXTRA" for c in changes)
            receipt = next(iter(flight.inventory(env)["assets"].values()))
            path = env.storage.path(receipt["object_ref"], receipt["version_id"])
            grant = uuid4()
            with psycopg.connect(env.owner) as c:
                c.execute(
                    """insert into ship_p1.access_grant values
                  ('DEMO',%s,'sender1',null,%s,'VIEW','1','{}',now()+interval '1 hour',null)""",
                    (grant, receipt["asset_id"]),
                )
            assert "READER_ACTIVE" in take(env)["blockers"]
            with psycopg.connect(env.owner) as c:
                c.execute("update ship_p1.access_grant set revoked_at=now() where grant_id=%s", (grant,))
            assert "READER_ACTIVE" not in take(env)["blockers"]
            data = path.read_bytes()
            try:
                path.write_bytes(data[:-1])
                corrupt = take(env)
                assert "INTEGRITY" in corrupt["blockers"]
                assert any(c["kind"] == "assets" for c in flight.compare(final, corrupt))
            finally:
                path.write_bytes(data)
            assert flight.compare(final, take(env)) == []


@pytest.fixture(scope="module")
def isolated(tmp_path_factory):
    home = tmp_path_factory.mktemp("switch-flight")
    with locked(home), Repository(home).live() as env:
        yield env


def test_h07_flight_job_content_and_status(isolated):
    env = isolated
    job = uuid4()
    baseline = take(env)
    try:
        with psycopg.connect(env.owner) as db:
            db.execute(
                """insert into ship_p1.job(tenant_id,job_id,kind,business_key,input_ref,state)
                           values('DEMO',%s,'EXPORT','hidden-order-name','{}','WAIT')""",
                (job,),
            )
        waiting = take(env)
        assert not waiting["blockers"] and waiting["counts"]["jobs"] == 1
        assert "hidden-order-name" not in json.dumps(waiting)
        assert len(flight.compare(baseline, waiting)) == 1
        with psycopg.connect(env.owner) as db:
            db.execute("update ship_p1.job set input_ref='{\"attempt\":2}' where job_id=%s", (job,))
        mutated = take(env)
        assert mutated["counts"] == waiting["counts"]
        assert [x["issue"] for x in flight.compare(waiting, mutated)] == ["CHANGED"]
        with psycopg.connect(env.owner) as db:
            db.execute("update ship_p1.job set state='RUNNING' where job_id=%s", (job,))
        running = take(env)
        assert running["counts"]["running"] == 1 and running["blockers"] == ["JOB_RUNNING"]
    finally:
        with psycopg.connect(env.owner) as db:
            db.execute("delete from ship_p1.job where job_id=%s", (job,))
    assert flight.compare(baseline, take(env)) == []


def test_h07_flight_unknown_delivery_never_republished(tmp_path):
    with (
        locked(tmp_path),
        open_generation(tmp_path / "delivery", b"D" * 32, "h07-mock-local", fresh=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=60) as client,
        closing(sqlite3.connect(env.root / "appeal.sqlite3")) as db,
    ):
        lab = (env, client)
        approved = approve(lab)
        assert approved["status"] == "APPROVED"
        lost = act(lab, "SUBMIT", scenario="LOST_ACK")
        assert lost["status"] == "UNCERTAIN" and not lost["receipt"]
        original = db.execute("select * from receipt").fetchall()
        assert len(original) == 1
        flight_state = take(env)
        assert flight_state["counts"]["uncertain"] == 1
        assert flight_state["blockers"] == ["DELIVERY_UNCERTAIN"]
        assert lost["reference"] not in json.dumps(flight_state)
        assert db.execute("select * from receipt").fetchall() == original
        assert act(lab, "RECONCILE")["receipt"]
        assert db.execute("select * from receipt").fetchall() == original
        reconciled = take(env)
        assert not reconciled["blockers"] and reconciled["counts"]["uncertain"] == 0
        assert any(
            x["kind"] == "appeal" and x["issue"] == "CHANGED"
            for x in flight.compare(flight_state, reconciled)
        )


def test_h07_flight_waiting_scan_not_silently_cancelled(isolated):
    with closing(sqlite3.connect(isolated.edge)) as db:
        sid = str(uuid4())
        try:
            with db:
                db.execute(
                    """insert into scan_inbox values('DEMO',?,'RC-02',1,?,'digest','WAITING',
                                 1,'private-scan',null)""",
                    (sid, str(uuid4())),
                )
            f = take(isolated)
            assert f["blockers"] == ["SCAN_WAITING"]
            assert f["stations"][1]["waiting"] == 1 and not f["stations"][0]["waiting"]
            assert "private-scan" not in json.dumps(f)
            assert db.execute("select state from scan_inbox where scan_id=?", (sid,)).fetchone() == (
                "WAITING",
            )
        finally:
            with db:
                db.execute("delete from scan_inbox where scan_id=?", (sid,))


@pytest.mark.parametrize(
    "state,transfer,field",
    [
        ("STARTING", "", "recording"),
        ("RECORDING", "", "recording"),
        ("CLOSING", "", "recording"),
        ("SEALED", "HASHED", "pending"),
        ("SEALED", "UPLOADING", "pending"),
        ("SEALED", "VERIFYING", "unverified"),
        ("SEALED", "SIGN_PENDING", "unverified"),
        ("SEALED", "VERIFIED", "verified"),
        ("QUARANTINED", "", "quarantined"),
    ],
)
def test_h07_flight_mutually_exclusive_progress(state, transfer, field):
    site = dict.fromkeys(flight.METRICS, 0)
    flight._tally(
        site, dict(state=state, transfer_state=transfer, verified=transfer == "VERIFIED", corrupt=False)
    )
    assert site.pop("sealed") == int(state == "SEALED")
    assert site[field] == sum(site.values()) == 1


@pytest.mark.parametrize("field", ["counts", "digest", "stations", "blockers"])
def test_h07_flight_aggregate_cannot_mask_drift(field):
    before: dict = dict(rows={}, digest="seal", counts={}, stations=[], blockers=[])
    after = deepcopy(before)
    after[field] = None
    assert flight.compare(before, after) == [dict(kind="summary", id="", issue="CHANGED", station="")]


def test_h07_flight_replacement_same_count():
    before: dict = {"rows": {}}
    after: dict = {"rows": {}}
    for state, key_id in ((before, "one"), (after, "two")):
        flight._put(state["rows"], "unpack_queue", key_id, {"note": "private"}, "RC-02")
    a = flight.compare(before, after)
    assert {x["issue"] for x in a} == {"EXTRA", "MISSING"}
    assert {x["id"] for x in a} == {digest(["unpack_queue", key]) for key in ("one", "two")}
    assert all(x["station"] == "RC-02" for x in a)


@pytest.mark.parametrize(
    "exc",
    [
        sqlite3.DatabaseError("private"),
        FileNotFoundError("private"),
        psycopg.OperationalError("private"),
        ValueError("private"),
    ],
)
def test_h07_flight_unreadable_never_permits_switch(monkeypatch, exc):
    def unavailable(env):
        raise exc

    monkeypatch.setattr(flight, "inventory", unavailable)
    f = flight.snapshot(None)
    assert f["blockers"] == ["CHECK_FAILED"] and "private" not in json.dumps(f)

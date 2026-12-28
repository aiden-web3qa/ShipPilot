"""Central dispatch under the same immediate SQLite transactions as the hub."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from copy import deepcopy
from uuid import uuid4

import pytest

from core.common import Problem, digest
from pilot import net_store as store

BASE = 1800000000
MAIN = "ST-03"
SPARE = "ST-04"
RC = "RC-02"
ACTOR = "manager8"
WHY = "已核对包裹和交接记录"
DEV = {k: uuid4().hex for k in (MAIN, SPARE, RC, "RC-03")}


@contextmanager
def transaction(path):
    with closing(sqlite3.connect(path)) as c, c:
        c.row_factory = sqlite3.Row
        c.execute("pragma foreign_keys=on")
        c.execute("begin immediate")
        yield c


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "store.sqlite3"
    with transaction(p) as c:
        store.init(c)
    return p


@pytest.fixture
def db(path):
    with transaction(path) as c:
        for station, device in DEV.items():
            store.bind(c, station, device, BASE)
            sync(c, 1, station=station)
        yield c


def command(c, action, now=BASE, **fields):
    return dict(id=uuid4().hex, revision=store.state(c, now)["revision"], action=action, **fields)


def act(c, action, now=BASE, actor=ACTOR, **fields):
    return store.action(c, actor, command(c, action, now, **fields), now)


def assign(c, station=MAIN, parcel="SAMPLE-01", now=BASE):
    return act(c, "assign", now, station=station, parcel=parcel)["jobs"][0]["id"]


def sync(c, seq, now=BASE, station=MAIN, **params):
    data = dict(seq=seq, health="OK", pending=0, event=None) | params
    return store.sync(c, station, DEV[station], data, now)


def event(job, op, at=BASE, station=MAIN, parcel="SAMPLE-01"):
    proof = None
    if op == "finish":
        proof = dict(weight_g=2200, frames=241)
        proof["sha256"] = digest(
            dict(
                format="net-sample/1",
                station=station,
                device=DEV[station],
                job=job,
                parcel=parcel,
                at=at,
                simulated=True,
                **proof,
            )
        )
    return dict(id=uuid4().hex, job=job, op=op, at=at, proof=proof)


def test_net_registration_and_fixture_do_not_invent_an_outage(path):
    with transaction(path) as c:
        initial = store.state(c, BASE)
        assert initial["enabled"] and initial["simulated"] and not initial["production_open"]
        assert initial["warehouse"] == "WH1" and not initial["alerts"]
        assert all(not s["device"] and not s["ready"] for s in initial["stations"])
        store.bind(c, MAIN, DEV[MAIN], BASE)
        before = store.state(c, BASE + 400)
        assert not before["alerts"] and not before["stations"][0]["online"]
        store.fixture_pulse(c, MAIN, BASE + 400)
        view = store.state(c, BASE + 400)
        assert view["stations"][0]["ready"] and view["revision"] == before["revision"]
        assign(c, now=BASE + 400)
        store.fixture_pulse(c, MAIN, BASE + 415)
        assert store.state(c, BASE + 415)["jobs"][0]["stage"] == "QUEUED"


def test_net_lost_response_reopen_and_recover_previous_assignment(path):
    with transaction(path) as c:
        store.bind(c, MAIN, DEV[MAIN], BASE)
        sync(c, 1)
        job = assign(c)
        first = sync(c, 2)
    with transaction(path) as c:
        store.init(c)
        assert sync(c, 2, BASE + 15) == first
        assert first["job"] == dict(id=job, stage="LEASED", parcel="SAMPLE-01")
        assert "receipt" not in first
        board = store.state(c, BASE + 15)
        assert board["stations"][0]["last"] == BASE
        assert not board["stations"][0]["online"]
        assert [a["code"] for a in board["alerts"]] == ["OFFLINE"]
        assert sum(e["action"] == "lease" for e in board["events"]) == 1


def test_net_pending_and_health_block_lease_then_claim_clear(db):
    job = assign(db)
    assert not sync(db, 2, pending=2)["job"]
    assert not sync(db, 3, health="CAMERA")["job"]
    assert not sync(db, 4)["job"]
    alert = store.state(db, BASE)["alerts"][0]
    assert alert["cleared"]
    act(db, "claim", alert=alert["id"])
    act(db, "close", alert=alert["id"], reason=WHY)
    assert sync(db, 5)["job"]["id"] == job


def test_net_transfers_both_ways_after_release_and_reacquires(db):
    job = assign(db)
    act(db, "transfer", station=SPARE, job=job, reason=WHY)
    assert not sync(db, 2)["job"]
    assert sync(db, 2, station=SPARE)["job"]["id"] == job
    with pytest.raises(Problem, match="NET_STAGE"):
        act(db, "transfer", station=MAIN, job=job, reason=WHY)
    assert not sync(db, 3, station=SPARE, event=event(job, "release"))["job"]
    act(db, "transfer", station=MAIN, job=job, reason=WHY)
    assert sync(db, 3)["job"]["stage"] == "LEASED"
    sync(db, 4, event=event(job, "start"))
    sync(db, 5, event=event(job, "release"))
    act(db, "resume", job=job, reason=WHY)
    assert sync(db, 6)["job"]["stage"] == "LEASED"
    assert len(store.state(db, BASE)["jobs"]) == 1


def test_net_cannot_transfer_unreleased_work_even_after_outage(db):
    job = assign(db)
    sync(db, 2)
    sync(db, 3, event=event(job, "start"))
    sync(db, 2, BASE + 9, station=SPARE)
    with pytest.raises(Problem, match="NET_STAGE"):
        act(db, "transfer", BASE + 11, station=SPARE, job=job, reason=WHY)
    assert store.state(db, BASE + 11)["jobs"][0]["stage"] == "CAPTURING"


@pytest.mark.parametrize("started", [False, True])
def test_net_revoked_lease_needs_review_and_must_not_revive(db, started):
    job = assign(db)
    sync(db, 2)
    if started:
        sync(db, 3, event=event(job, "start"))
    store.revoke(db, MAIN, BASE)
    view = store.state(db, BASE)
    assert view["jobs"][0]["stage"] == "HOLD"
    assert not view["stations"][0]["device"]
    with pytest.raises(Problem, match="NET_AUTH"):
        sync(db, 3)
    with pytest.raises(Problem, match="NET_STAGE"):
        act(db, "transfer", job=job, reason=WHY, station=SPARE)
    act(db, "review", job=job, reason=WHY)
    act(db, "transfer", job=job, reason=WHY, station=SPARE)
    assert sync(db, 2, station=SPARE)["job"]["id"] == job
    replacement = uuid4().hex
    store.bind(db, MAIN, replacement, BASE)
    assert not store.sync(db, MAIN, replacement, dict(seq=1, health="OK", pending=0, event=None), BASE)[
        "job"
    ]
    alert = store.state(db, BASE)["alerts"][0]
    assert alert["code"] == "REVOKED" and alert["cleared"]
    with pytest.raises(Problem, match="NET_AUTH"):
        sync(db, 3)


def test_net_offline_upload_never_repeats_completion_after_commit(db):
    job = assign(db)
    sync(db, 2)
    start = event(job, "start", BASE + 700)
    finish = event(job, "finish", BASE + 86500)
    assert sync(db, 3, BASE + 90000, pending=2, health="SCANNER", event=start)["ack"] == start["id"]
    result = sync(db, 4, BASE + 90001, pending=1, event=finish)
    assert result["ack"] == finish["id"] and not result["job"]
    assert result == sync(db, 4, BASE + 90002, pending=1, event=finish)
    board = store.state(db, BASE + 90002)
    record = board["jobs"][0]
    assert record["stage"] == "DONE" and len(record["receipt"]) == 32
    assert result["receipt"] == record["receipt"]
    assert sum(e["action"] == "finish" for e in board["events"]) == 1
    assert finish["proof"]["sha256"] not in json.dumps(board)
    with pytest.raises(Problem, match="NET_CONFLICT"):
        sync(db, 5, BASE + 90003, event=finish)


@pytest.mark.parametrize("field,value", [("weight_g", 1801), ("frames", 408), ("sha256", "f" * 64)])
def test_net_proof_binds_measured_fields_and_fails_atomically(path, field, value):
    with transaction(path) as c:
        store.bind(c, MAIN, DEV[MAIN], BASE)
        sync(c, 1)
        job = assign(c)
        sync(c, 2)
        sync(c, 3, event=event(job, "start"))
    good = event(job, "finish")
    broken = deepcopy(good)
    broken["proof"][field] = value
    with pytest.raises(Problem, match="NET_PROOF"), transaction(path) as c:
        sync(c, 4, event=broken)
    with transaction(path) as c:
        assert store.state(c, BASE)["jobs"][0]["stage"] == "CAPTURING"
        assert sync(c, 4, event=good)["ack"] == good["id"]


def test_net_parallel_supervisors_and_lease_share_one_snapshot(path):
    with transaction(path) as c:
        for s in (MAIN, SPARE):
            store.bind(c, s, DEV[s], BASE)
            sync(c, 1, station=s)
        a = command(c, "assign", station=MAIN, parcel="CODE-01")
        b = command(c, "assign", station=SPARE, parcel="CODE-01")

    def dispatch(req):
        try:
            with transaction(path) as c:
                store.action(c, ACTOR, req, BASE)
                return "OK"
        except Problem as exc:
            return exc.code

    with ThreadPoolExecutor(2) as executor:
        assert sorted(executor.map(dispatch, (a, b))) == ["NET_STALE", "OK"]
    with transaction(path) as c:
        assert len(store.state(c, BASE)["jobs"]) == 1


@pytest.mark.parametrize("fault", ["CAMERA", "SCANNER", "SCALE", "LOW_DISK", "STOPPED"])
def test_net_fault_deduplicated_reassigned_and_cleared_only_by_owner(db, fault):
    sync(db, 2, health=fault)
    sync(db, 3, BASE + 3, health=fault)
    board = store.state(db, BASE + 3)
    assert len(board["alerts"]) == 1 and not board["stations"][0]["ready"]
    alert = board["alerts"][0]
    assert alert["code"] == fault and alert["first"] == BASE
    ident = alert["id"]
    with pytest.raises(Problem, match="NET_BLOCKED"):
        assign(db, now=BASE + 3)
    act(db, "claim", BASE + 3, alert=ident)
    with pytest.raises(Problem, match="NET_ALERT"):
        act(db, "close", BASE + 3, alert=ident, reason=WHY)
    sync(db, 4, BASE + 4, health="SCALE" if fault == "CAMERA" else "CAMERA")
    assert not next(a["cleared"] for a in store.state(db, BASE + 4)["alerts"] if a["id"] == ident)
    sync(db, 5, BASE + 5)
    board = act(db, "claim", BASE + 5, actor="peer", alert=ident)
    assert board["events"][0]["detail"].endswith(ACTOR + " → peer")
    with pytest.raises(Problem, match="NET_OWNER") as error:
        act(db, "close", BASE + 5, alert=ident, reason=WHY)
    assert error.value.status == 403
    act(db, "close", BASE + 5, actor="peer", alert=ident, reason=WHY)
    with pytest.raises(Problem, match="NET_ALERT"):
        act(db, "claim", BASE + 5, alert=ident)
    assert not store.state(db, BASE + 5)["stations"][0]["ready"]


def test_net_no_heartbeat_cannot_cure_old_signal(db):
    sync(db, 2, health="SCANNER")
    sync(db, 3, BASE + 1)
    assert next(a["cleared"] for a in store.state(db, BASE + 10)["alerts"] if a["station"] == MAIN)
    lost = store.state(db, BASE + 11)
    station_alerts = [a for a in lost["alerts"] if a["station"] == MAIN]
    assert {a["code"] for a in station_alerts} == {"OFFLINE", "SCANNER"}
    assert all(not a["cleared"] for a in station_alerts)
    sync(db, 4, BASE + 12, health="SCANNER")
    assert not store.state(db, BASE + 12)["stations"][0]["ready"]
    sync(db, 5, BASE + 13)
    for a in station_alerts:
        act(db, "claim", BASE + 13, alert=a["id"])
        act(db, "close", BASE + 13, alert=a["id"], reason=WHY)
    assert store.state(db, BASE + 13)["stations"][0]["ready"]


def test_net_one_station_restart_cannot_receive_another_stations_payload(db):
    parcel = "SHIP-PRIVATE-123"
    job = assign(db, parcel=parcel)
    sync(db, 2)
    reply = sync(db, 2, station=RC)
    assert parcel not in json.dumps(reply) and job not in json.dumps(reply)
    with pytest.raises(Problem, match="NET_STAGE"):
        sync(db, 3, station=RC, event=event(job, "start"))
    with pytest.raises(Problem, match="NET_AUTH"):
        store.sync(db, MAIN, DEV[RC], dict(seq=3, health="OK", event=None, pending=0), BASE)
    assert store.state(db, BASE)["jobs"][0]["stage"] == "LEASED"


@pytest.mark.parametrize("target", [MAIN, RC, "RC-03"])
def test_net_transfer_only_to_other_same_role(db, target):
    job = assign(db)
    with pytest.raises(Problem, match="NET_CONFLICT"):
        act(db, "transfer", station=target, reason=WHY, job=job)
    assert sync(db, 2)["job"]["id"] == job


def test_net_busy_and_pending_targets_block_transfer_or_resume(db):
    job = assign(db)
    assign(db, SPARE, "SPARE-01")
    with pytest.raises(Problem, match="NET_BUSY"):
        act(db, "transfer", station=SPARE, reason=WHY, job=job)
    sync(db, 2)
    sync(db, 3, event=event(job, "release"), pending=1)
    with pytest.raises(Problem, match="NET_BLOCKED"):
        act(db, "resume", reason=WHY, job=job)
    sync(db, 4, pending=0)
    assign(db, MAIN, "MAIN-02")
    with pytest.raises(Problem, match="NET_BUSY"):
        act(db, "resume", reason=WHY, job=job)


def test_net_claim_is_not_a_device_command_and_release_needs_no_healthy_signal(db):
    job = assign(db, RC)
    leased = sync(db, 2, station=RC)
    assert leased["job"]["id"] == job
    rejected = sync(db, 3, station=RC, event=event(job, "release"), pending=1, health="LOW_DISK")
    assert rejected["job"] is None and "receipt" not in rejected
    assert store.state(db, BASE)["jobs"][0]["stage"] == "RELEASED"
    act(db, "transfer", station="RC-03", reason=WHY, job=job)
    assert sync(db, 2, station="RC-03")["job"]["id"] == job


@pytest.mark.parametrize("offset,accepted", [(-91, False), (-90, True), (86399, True), (86400, False)])
def test_net_offline_window_and_server_time(db, offset, accepted):
    job = assign(db)
    sync(db, 2)
    started = event(job, "start", BASE + offset)
    if accepted:
        assert sync(db, 3, BASE + 90000, event=started)["ack"] == started["id"]
    else:
        with pytest.raises(Problem, match="NET_TIME"):
            sync(db, 3, BASE + 90000, event=started)


def test_net_ordered_heartbeat_cannot_be_rewritten_or_reset(db):
    response = sync(db, 2)
    invalid: list[tuple[int, dict]] = [(1, {}), (4, {}), (2, {"health": "CAMERA"}), (2, {"pending": 3})]
    for seq, changes in invalid:
        with pytest.raises(Problem, match="NET_SEQUENCE"):
            sync(db, seq, BASE + 2, **changes)
    assert response == sync(db, 2, BASE + 4)
    with pytest.raises(Problem, match="NET_TIME"):
        sync(db, 3, BASE - 1)
    assert not store.state(db, BASE)["alerts"]


def test_net_rejects_duplicate_ids_wrong_terminal_order_and_bad_event_times(db):
    job = assign(db)
    sync(db, 2)
    with pytest.raises(Problem, match="NET_STAGE"):
        sync(db, 3, event=event(job, "finish"))
    with pytest.raises(Problem, match="NET_TIME"):
        sync(db, 3, event=event(job, "start", BASE + 91))
    started = event(job, "start", BASE + 1)
    sync(db, 3, event=started)
    with pytest.raises(Problem, match="NET_CONFLICT"):
        sync(db, 4, event=started)
    with pytest.raises(Problem, match="NET_TIME"):
        sync(db, 4, event=event(job, "finish", BASE))
    with pytest.raises(Problem, match="NET_STAGE"):
        sync(db, 4, event=event(job, "start", BASE + 1))
    assert sync(db, 4, event=event(job, "finish", BASE + 1))["receipt"]
    with pytest.raises(Problem, match="NET_STAGE"):
        sync(db, 5, event=event(job, "release", BASE + 1))


def test_net_commands_are_scoped_to_actor_body_and_revision(db):
    cmd = command(db, "assign", station=MAIN, parcel="PARCEL-1")
    assert not store.action(db, ACTOR, cmd, BASE)["replayed"]
    sync(db, 2)
    retried = store.action(db, ACTOR, cmd, BASE + 1)
    assert retried["replayed"] and retried["jobs"][0]["stage"] == "LEASED"
    with pytest.raises(Problem, match="NET_CONFLICT"):
        store.action(db, "lead2", cmd, BASE + 1)
    with pytest.raises(Problem, match="NET_CONFLICT"):
        store.action(db, ACTOR, dict(cmd, parcel="PARCEL-2"), BASE + 1)
    with pytest.raises(Problem, match="NET_STALE"):
        store.action(db, ACTOR, dict(cmd, id=uuid4().hex), BASE + 1)
    with pytest.raises(Problem, match="NET_CONFLICT"):
        assign(db, RC, "PARCEL-1", BASE + 1)


def test_net_device_id_is_never_reused_after_revoke(db):
    with pytest.raises(Problem, match="NET_CONFLICT"):
        store.bind(db, MAIN, uuid4().hex, BASE)
    store.revoke(db, MAIN, BASE)
    with pytest.raises(Problem, match="NET_CONFLICT"):
        store.bind(db, MAIN, DEV[MAIN], BASE)
    with pytest.raises(Problem, match="NET_CONFLICT"):
        store.bind(db, MAIN, DEV[SPARE], BASE)
    with pytest.raises(Problem, match="NET_CONFLICT"):
        store.revoke(db, MAIN, BASE)


def test_net_pending_assignment_can_move_without_losing_other_station(db):
    job = assign(db)
    store.revoke(db, MAIN, BASE)
    assert store.state(db, BASE)["jobs"][0]["stage"] == "QUEUED"
    act(db, "transfer", job=job, station=SPARE, reason=WHY)
    assert sync(db, 2, station=SPARE)["job"]["id"] == job


def test_net_bounded_board_retains_open_items_and_parcel_history(db):
    first = assign(db)
    sync(db, 2)
    sync(db, 3, event=event(first, "release"))
    sync(db, 2, station=SPARE, health="CAMERA")
    for n in range(102):
        parcel = f"TEST-{n}"
        job = assign(db, MAIN, parcel)
        sync(db, 4 + 3 * n)
        sync(db, 5 + 3 * n, event=event(job, "start"))
        sync(db, 6 + 3 * n, event=event(job, "finish", parcel=parcel))
    board = store.state(db, BASE)
    assert len(board["events"]) == 200 and len(board["jobs"]) == 101
    assert board["jobs"][-1]["id"] == first and board["jobs"][-1]["stage"] == "RELEASED"
    assert board["alerts"][0]["code"] == "CAMERA"
    with pytest.raises(Problem, match="NET_CONFLICT"):
        assign(db, parcel="TEST-0")
    assert db.execute("select count(*) from net_upload where receipt is not null").fetchone()[0] == 102


@pytest.mark.parametrize(
    "changes",
    [
        {"id": "not-an-id"},
        {"revision": True},
        {"revision": -1},
        {"parcel": "ábc"},
        {"parcel": "123\n"},
        {"parcel": "-TEST"},
        {"station": "X"},
        {"station": {}},
        {"user": "someone"},
        {"action": "finish"},
        {"action": []},
        {"parcel": "#"},
        {"revision": 2**53},
    ],
)
def test_net_action_schema(db, changes):
    data = command(db, "assign", station=MAIN, parcel="SAMPLE-01") | changes
    with pytest.raises(Problem, match="FIELDS"):
        store.action(db, ACTOR, data, BASE)


@pytest.mark.parametrize(
    "changes",
    [
        {"health": "ok"},
        {"pending": True},
        {"seq": 0},
        {"pending": -1},
        {"seq": True},
        {"event": []},
        {"event": {"op": "finish"}},
        {"seq": 2**53},
        {"extra": {}},
    ],
)
def test_net_report_schema(db, changes):
    data = dict(seq=2, pending=0, health="OK", event=None) | changes
    with pytest.raises(Problem, match="FIELDS"):
        store.sync(db, MAIN, DEV[MAIN], data, BASE)


@pytest.mark.parametrize(
    "proof",
    [
        {"frames": 0},
        {"weight_g": 0},
        {"frames": True},
        {"weight_g": True},
        {"frames": 10000001},
        {"weight_g": 100001},
        {"sha256": "f" * 65},
        {"path": "C:/file"},
    ],
)
def test_net_proof_schema(db, proof):
    job = assign(db)
    sync(db, 2)
    sync(db, 3, event=event(job, "start"))
    packet = event(job, "finish")
    packet["proof"].update(proof)
    with pytest.raises(Problem, match="FIELDS"):
        sync(db, 4, event=packet)


def completed(c):
    job = assign(c)
    sync(c, 2)
    sync(c, 3, event=event(job, "start"))
    finish = event(job, "finish", at=BASE + 2)
    receipt = sync(c, 4, BASE + 3, event=finish)["receipt"]
    return receipt, finish


def test_net_verify_historical_receipt_after_replacement(path):
    with transaction(path) as c:
        store.bind(c, MAIN, DEV[MAIN], BASE)
        sync(c, 1)
        receipt, finish = completed(c)
        store.revoke(c, MAIN, BASE + 4)
        store.bind(c, MAIN, uuid4().hex, BASE + 5)
    with transaction(path) as c:
        info = store.verify(c, receipt)
        assert info == dict(
            verified=True,
            simulated=True,
            production_open=False,
            warehouse="WH1",
            station=MAIN,
            parcel="SAMPLE-01",
            receipt=receipt,
            sha256=finish["proof"]["sha256"],
            weight_g=2200,
            frames=241,
            at=BASE + 2,
            received=BASE + 3,
        )
        assert DEV[MAIN] not in json.dumps(info)


def test_net_verify_after_repeated_lease_and_release(db):
    job = assign(db)
    sync(db, 2)
    sync(db, 3, event=event(job, "start"))
    sync(db, 4, event=event(job, "release"))
    act(db, "resume", job=job, reason=WHY)
    sync(db, 5)
    sync(db, 6, event=event(job, "start"))
    receipt = sync(db, 7, event=event(job, "finish"))["receipt"]
    assert store.verify(db, receipt)["verified"]
    assert db.execute("select count(*) from net_upload where op='start'").fetchone()[0] == 2


@pytest.mark.parametrize(
    "stmt",
    [
        "update net_job set started=started-1",
        "update net_job set leased=leased+1",
        "update net_job set stage='RELEASED'",
        "update net_job set parcel='OTHER-1'",
        "update net_job set receipt='123'",
        "update net_job set device=(select device from net_lane where station='RC-02')",
        "update net_log set detail='other' where action='finish'",
        "update net_log set actor='other' where action='finish'",
        "update net_upload set at=at+1 where op='finish'",
        "update net_upload set received=received+1 where op='finish'",
        "update net_upload set id='not-an-id' where op='finish'",
        "update net_upload set seq=seq+1 where op='finish'",
        "update net_upload set op='release' where op='start'",
        "delete from net_upload where op='start'",
        "update net_binding set at=at-1",
        "update net_binding set station='RC-02' where station='ST-03'",
        "update net_upload set proof=null where op='finish'",
        "update net_upload set proof='not json' where op='finish'",
        "update net_upload set proof=replace(proof,'2200','2210') where op='finish'",
        "update net_upload set proof=replace(proof,'true','1') where op='finish'",
        "update net_upload set proof=replace(proof,'1800000002','1800000002.0') where op='finish'",
        "update net_upload set proof=replace(proof,'ST-03','ST-04') where op='finish'",
        "update net_upload set proof=replace(proof,'net-sample/1','net-sample/2') where op='finish'",
        "update net_upload set proof=replace(proof,'{','{\"unexpected\":1,') where op='finish'",
    ],
)
def test_net_verify_disagrees_with_stored_receipt(db, stmt):
    receipt, _ = completed(db)
    db.execute(stmt)
    with pytest.raises(Problem, match="NET_PROOF") as error:
        store.verify(db, receipt)
    assert error.value.status == 409


def test_net_unrecognized_and_invalid_receipt_do_not_verify(db):
    with pytest.raises(Problem, match="NET_RECEIPT") as missing:
        store.verify(db, uuid4().hex)
    assert missing.value.status == 404
    with pytest.raises(Problem, match="FIELDS") as malformed:
        store.verify(db, "ABC")
    assert malformed.value.status == 422

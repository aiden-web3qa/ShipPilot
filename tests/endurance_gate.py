"""H03 acceptance on the real local HTTP / SQLite / object / PostgreSQL path."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import httpx
import pytest

from core.common import Problem
from edge.runtime import transaction
from lab.cluster import temporary
from lab.runtime import laboratory
from lab.server import serve
from pilot import (
    endurance,
    endurance_api,
    endurance_ledger,
    endurance_model,
    endurance_samples,
    gate,
    watch,
)
from pilot.verify_report import verify
from tests import pilot_admission as pilot
from tests import shift_watch as shift
from tests.test_pipeline import make_session, seed, submit
from tests.test_service import key
from tests.test_station import packet, send

ST = "ST-03"
RC = "RC-02"
DEST = Path(os.environ.get("ENDURANCE_REPORT", "artifacts/endurance"))


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    with (
        temporary() as owner,
        laboratory(owner, tmp_path_factory.mktemp("endurance"), pilot=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=40) as h,
    ):
        seed(env, h)
        yield env, h


@pytest.fixture
def line(server):
    env, h = server

    with transaction(env.edge) as c:
        for table in ("endurance_request", "endurance_event", "shift_history", "shift_command"):
            c.execute("delete from " + table)
        c.execute("update endurance_state set revision=0,head=null")
        for site in (ST, RC):
            c.execute(
                "update shift_watch set body=?,head=null where station=?",
                (gate.encode(watch.origin(site)), site),
            )
    return server


def get(line, site=ST, route="state", user="lead", status=200):
    env, h = line
    response = h.get("/endurance/" + route, params={"station": site}, headers=env.headers(user))
    assert response.status_code == status, response.text[:360]
    return response.json()


def act(line, op, site=ST, who="lead", expect=200, rev=None, idem=None, **kw):
    env, h = line
    if rev is None:
        rev = get(line, site)["revision"]
    r = h.post(
        "/endurance/actions",
        json=dict(station=site, action=op, revision=rev, **kw),
        headers=env.headers(who, idem or key()),
    )
    assert r.status_code == expect, r.text[:460]
    return r.json()


def model(line, scenario="NORMAL", **kwargs):
    return act(line, "MODEL", scenario=scenario, options=endurance_model.DEFAULT, **kwargs)


def alert(line, **kwargs):
    return act(line, "ALERT", shift_revision=get(line)["shift_revision"], **kwargs)


def test_C01_contract_scope(line):
    env, h = line
    doc = json.loads(Path("contracts/endurance.json").read_bytes())
    assert {
        f"{v} {r.path}"
        for r in env.app.routes
        if getattr(r, "path", "").startswith("/endurance/")
        for v in r.methods
    } == set(doc["routes"])
    assert doc["format"] == endurance.FORMAT
    assert {k: set(v) for k, v in doc["actions"].items()} == endurance_api.FIELDS
    assert set(doc["scenarios"]["model"]) == set(endurance_model.SCENARIOS)
    assert set(doc["scenarios"]["samples"]) == set(endurance_samples.SCENARIOS)
    assert h.get("/endurance/state?station=ST-03").status_code == 401
    for route in ("state", "report"):
        get(line, user="reviewer", route=route, status=403)
        get(line, site="ST-99", route=route, status=422)
    model(line, who="reviewer", expect=403)
    assert get(line)["revision"] == 0


@pytest.mark.parametrize(
    "patch",
    [
        {"station": []},
        {"station": "ST-01"},
        {"action": "IMPORT"},
        {"revision": True},
        {"revision": -1},
        {"scenario": {}},
        {"scenario": "LINK_FLAP"},
        {"path": "outside"},
        {"options": {}},
        {"options": dict(endurance_model.DEFAULT, uplink_mbps=True)},
        {"options": dict(endurance_model.DEFAULT, free_gb=1001)},
        {"options": dict(endurance_model.DEFAULT, orders_per_hour=0)},
        {"options": dict(endurance_model.DEFAULT, host="file")},
        {"production_open": True},
    ],
)
def test_C02_limits(line, patch):
    env, h = line
    b = dict(station=ST, action="MODEL", scenario="NORMAL", revision=0, options=endurance_model.DEFAULT)
    r = h.post("/endurance/actions", json={**b, **patch}, headers=env.headers("lead", key()))
    assert r.status_code == 422, r.text[:150]


def test_C03_retry_revision_and_recheck(line):
    token = key()
    first = model(line, "LOW_DISK", idem=token)
    assert first["can_alert"] and not shift.get(line)["blocked"]
    assert first == model(line, "LOW_DISK", idem=token, rev=0)
    assert model(line, idem=token, expect=409)["code"] == "KEY_REUSED"
    assert model(line, rev=0, expect=409)["code"] == "STALE_REVISION"
    assert not model(line)["can_alert"]
    assert alert(line, expect=409)["code"] == "NO_ALERT"
    assert get(line, RC)["revision"] == 0


def test_C04_empty_and_signed_history(line):
    empty = act(line, "LEDGER", RC)
    assert not empty["can_alert"] and not empty["ledger"]["passed"]
    assert model(line, "FLAPPING")["model"]["passed"]
    assert act(line, "SAMPLES", scenario="BYTE_MISMATCH")["can_alert"]
    assert act(line, "SAMPLES", scenario="NORMAL", who="both")["samples"]["passed"]
    p = get(line, route="report")
    assert len(p["report"]["results"]) == 3
    assert verify(p, p["fingerprint"]) == p["sha256"]
    with pytest.raises(Problem):
        verify(p, "1" * 64)
    p["report"]["results"]["2"]["passed"] = True
    with pytest.raises(Problem):
        verify(p, p["fingerprint"])
    with pytest.raises(Problem):
        endurance.validate_export(p["report"])


def test_C05_promote_and_independent_resume(line):
    env, h = line
    b = packet(h, env)
    bad = act(line, "SAMPLES", scenario="MISSING_LINK")
    assert bad["can_alert"] and bad["incident"] is None
    token = key()
    stop = alert(line, idem=token)
    assert stop["incident"]["kind"] == "BACKLOG" and not stop["can_alert"]
    assert not shift.get(line, RC)["blocked"]
    assert send(h, env, b).json()["code"] == "SHIFT_BUSY"
    assert stop == act(line, "ALERT", shift_revision=0, rev=1, idem=token)
    alert(line, expect=409)
    shift.act(line, "CLAIM")
    assert shift.check(line)["incident"]["check"]["passed"]
    shift.act(line, "RESUME", expect=403)
    assert not shift.act(line, "RESUME", who="both")["blocked"]
    assert not get(line)["can_alert"]
    assert model(line, "WRONG_RECEIPT")["can_alert"]


def test_C06_shift_changed_and_handover(line):
    model(line, "SHIFT_GAP")
    shift.act(line, "HANDOVER")
    assert act(line, "ALERT", shift_revision=0, expect=409)["code"] == "SHIFT_CHANGED"
    assert not get(line)["can_alert"]
    alert(line, expect=409)
    assert not shift.get(line)["incident"]


def test_C07_paused_diagnosis_only(line):
    assert pilot.shop_toggle(line, False).is_success
    try:
        assert model(line, "SLOW_UPLINK")["snapshot"]["shop_paused"]
        assert alert(line)["incident"]["kind"] == "BACKLOG"
        assert get(line)["production_open"] is False
    finally:
        assert pilot.shop_toggle(line, True).is_success


@pytest.mark.parametrize("column", ["body", "result", "head"])
def test_C08_reject_damaged_log(line, column):
    env, _ = line
    model(line)
    with transaction(env.edge) as c:
        if column == "head":
            c.execute("update endurance_state set head='other' where station=?", (ST,))
        else:
            row = json.loads(
                c.execute("select " + column + " from endurance_event where station=?", (ST,)).fetchone()[0]
            )
            if column == "body":
                row["actor"] = "both"
            else:
                row = {}
            c.execute("update endurance_event set " + column + "=? where station=?", (gate.encode(row), ST))
    get(line, route="report", status=409)
    get(line, status=409)


def test_C09_alert_during_calculation(line, monkeypatch):
    started, release = Event(), Event()
    real = endurance_model.run
    model(line, "LOW_DISK")

    def slow(*args):
        started.set()
        assert release.wait(12)
        return real(*args)

    monkeypatch.setattr(endurance_model, "run", slow)
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(model, line, expect=409)
        try:
            assert started.wait(10)
            assert alert(line)["incident"]
        finally:
            release.set()
        assert job.result()["code"] == "STALE_REVISION"
    assert not get(line)["model"]["passed"]


def test_C10_pending_recovery_integrity_and_export(line):
    env, h = line
    eid = make_session(env, h, label="C10")
    state = act(line, "LEDGER")
    assert state["ledger"]["metrics"]["pending"] == 1 and not state["ledger"]["metrics"]["differences"], (
        state["ledger"]
    )
    assert submit(env, h, eid)["integrity"] == "VERIFIED"
    assert get(line)["ledger_stale"] and not get(line)["can_alert"]
    assert alert(line, expect=409)["code"] == "RECHECK_REQUIRED"
    done = act(line, "LEDGER")
    assert done["ledger"]["passed"], done["ledger"]
    assert get(line, RC)["ledger"] is None
    assert eid not in json.dumps(act(line, "LEDGER", RC))
    with transaction(env.edge) as c:
        rel = c.execute("select rel_path from local_asset where evidence_id=?", (eid,)).fetchone()[0]
        obj = json.loads(
            c.execute("select objects from trusted_receipt where evidence_id=?", (eid,)).fetchone()[0]
        )[0]
    local = env.edge.parent / rel
    remote = env.storage.path(obj["object_ref"], obj["version_id"])
    for path in (local, remote):
        raw = path.read_bytes()
        try:
            path.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
            fault = act(line, "LEDGER")
            assert fault["ledger"]["metrics"]["differences"] == 1 and fault["can_alert"]
            if path == remote:
                alert(line)
                shift.act(line, "CLAIM")
                shift.check(line)
                assert shift.act(line, "RESUME", who="both", expect=409)["code"] == "LEDGER_REQUIRED"
        finally:
            path.write_bytes(raw)
    assert act(line, "LEDGER")["ledger"]["passed"]
    assert not shift.act(line, "RESUME", who="both")["blocked"]
    model(line)
    act(line, "SAMPLES", scenario="NORMAL")
    p = get(line, route="report")
    assert verify(p, p["fingerprint"]) == p["sha256"]
    for secret in (rel, "OUT-0081", "signature_b64", obj["object_ref"]):
        assert secret not in json.dumps(p)
    DEST.mkdir(exist_ok=True, parents=True)
    (DEST / "station.json").write_text(json.dumps(p, ensure_ascii=False, indent=2), "utf8")


def test_C11_offline_no_remote_io_and_bad_receipt(line, monkeypatch):
    env, h = line
    eid = make_session(env, h, label="C11")
    submit(env, h, eid)
    env.supervisor.offline.add(ST)
    try:
        with monkeypatch.context() as m:
            m.setattr(env.storage, "path", lambda *a: pytest.fail("remote read while offline"))
            data = act(line, "LEDGER")["ledger"]
            assert not data["passed"] and data["metrics"]["rows"][0]["status"] == "PENDING"
    finally:
        env.supervisor.offline.discard(ST)
    assert get(line)["ledger_stale"]
    with transaction(env.edge) as c:
        old = c.execute("select packet from trusted_receipt where evidence_id=?", (eid,)).fetchone()[0]
        c.execute("update trusted_receipt set packet='{}' where evidence_id=?", (eid,))
    try:
        assert act(line, "LEDGER")["ledger"]["metrics"]["differences"] == 1
    finally:
        with transaction(env.edge) as c:
            c.execute("update trusted_receipt set packet=? where evidence_id=?", (old, eid))
    assert act(line, "LEDGER")["ledger"]["passed"]


def test_C12_changed_capture_discarded(line, monkeypatch):
    env, _ = line
    real = endurance_ledger.run

    def changing(env, data):
        env.supervisor.offline.add(RC)
        return real(env, data)

    monkeypatch.setattr(endurance_ledger, "run", changing)
    try:
        assert act(line, "LEDGER", RC, expect=409)["code"] == "RECHECK_REQUIRED"
        assert get(line, RC)["revision"] == 0
    finally:
        env.supervisor.offline.discard(RC)


def test_C13_hold_still_allows_sealing(line, monkeypatch):
    env, h = line
    model(line, "LOW_DISK")
    replay = env.supervisor.replay

    def stop(*args, **kwargs):
        state = alert(line)
        assert state["snapshot"]["active"] == 1 and state["incident"]
        return replay(*args, **kwargs)

    monkeypatch.setattr(env.supervisor, "replay", stop)
    eid = make_session(env, h, label="C13")
    with transaction(env.edge) as c:
        assert c.execute("select 1 from sealed_manifest where evidence_id=?", (eid,)).fetchone()
    assert shift.get(line)["blocked"]


def test_C14_manually_registered_backlog_also_needs_reconciliation(line):
    env, h = line
    eid = make_session(env, h, label="C14", station=RC)
    submit(env, h, eid)
    with transaction(env.edge) as c:
        rel = c.execute("select rel_path from local_asset where evidence_id=?", (eid,)).fetchone()[0]
    path = env.edge.parent / rel
    assert act(line, "LEDGER", RC)["ledger"]["passed"]
    raw = path.read_bytes()
    try:
        path.write_bytes(raw + b"x")
        assert get(line, RC)["ledger_stale"]
        assert act(line, "LEDGER", RC)["can_alert"]
        shift.begin(line, "BACKLOG", site=RC)
        shift.check(line, site=RC)
        assert shift.act(line, "RESUME", site=RC, who="both", expect=409)["code"] == "LEDGER_REQUIRED"
    finally:
        path.write_bytes(raw)
    assert act(line, "LEDGER", RC)["ledger"]["passed"]
    assert not shift.act(line, "RESUME", site=RC, who="both")["blocked"]


def test_C15_fault_ids_are_the_affected_evidence(line):
    env, h = line
    eid = make_session(env, h, label="C15", station=RC)
    assert act(line, "LEDGER", RC)["can_alert"]
    act(line, "ALERT", RC, shift_revision=0)
    assert shift.get(line, RC)["incident"]["affected"] == [eid]
    submit(env, h, eid)


def test_C16_promotion_rolls_back_if_history_write_fails(line, monkeypatch):
    env, _ = line
    model(line, "LOW_DISK")
    original = watch.transition

    def fail(*args):
        original(*args)
        raise Problem(409, "INTERRUPTED")

    monkeypatch.setattr(watch, "transition", fail)
    assert alert(line, expect=409)["code"] == "INTERRUPTED"
    assert not shift.get(line)["blocked"]
    assert get(line)["can_alert"] and get(line)["revision"] == 1

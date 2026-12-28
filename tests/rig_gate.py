"""Check station-specific equipment holds against real ticket, scan, signature and handover paths."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event

import httpx
import pytest

from core.common import Problem
from edge.runtime import transaction
from lab.cluster import temporary
from lab.runtime import laboratory
from lab.server import serve
from pilot import gate, rig, rig_api, rig_io, rig_video, watch
from pilot.verify_report import verify
from tests import pilot_admission as pilot
from tests import shift_watch as shift
from tests.test_pipeline import make_session, seed
from tests.test_service import key
from tests.test_station import command, packet, send, station, wait

ST = "ST-03"
RC = "RC-02"
DEST = Path(os.environ.get("RIG_REPORT", "artifacts/rig"))


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    with (
        temporary() as owner,
        laboratory(owner, tmp_path_factory.mktemp("rig"), pilot=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=40) as h,
    ):
        seed(env, h)
        yield env, h


@pytest.fixture
def line(server):
    env, h = server
    # Fresh gate fixture per test; never delete or alter packets, receipts or active captures.
    with transaction(env.edge) as c:
        for table in ("rig_request", "rig_result", "rig_event", "shift_history", "shift_command"):
            c.execute("delete from " + table)
        for s in (ST, RC):
            c.execute(
                "update rig_state set body=?,head=null where station=?", (gate.encode(rig.origin(s)), s)
            )
            c.execute(
                "update shift_watch set body=?,head=null where station=?", (gate.encode(watch.origin(s)), s)
            )
    return env, h


def get(line, site=ST, route="state", user="lead", status=200):
    env, h = line
    response = h.get("/rig/" + route, params={"station": site}, headers=env.headers(user))
    assert response.status_code == status, response.text[:360]
    return response.json()


def act(line, op, site=ST, who="lead", expect=200, rev=None, idem=None, **kw):
    env, h = line
    if rev is None:
        rev = get(line, site)["revision"]
    r = h.post(
        "/rig/actions",
        json=dict(station=site, action=op, revision=rev, **kw),
        headers=env.headers(who, idem or key()),
    )
    assert r.status_code == expect, r.text[:460]
    return r.json()


def arm(line, site=ST, n=2, **kw):
    return act(line, "ARM", site, channels=n, **kw)


def run(line, group="io", scenario="NORMAL", site=ST, **kw):
    return act(line, "CHECK", site, group=group, scenario=scenario, **kw)


def pending(line, site=ST):
    arm(line, site)
    run(line, site=site)
    state = run(line, "video", site=site)
    assert state["eligible"] and state["blocked"]
    return act(line, "REQUEST", site)


def approved(line, site=ST):
    pending(line, site)
    data = act(line, "APPROVE", site, who="both")
    assert not data["blocked"] and data["approver"] == "both"
    return data


def test_E01_scope_routes_and_inventory(line):
    env, h = line
    contract = json.loads(Path("contracts/rig.json").read_bytes())
    routes = {
        f"{verb} {r.path}"
        for r in env.app.routes
        if getattr(r, "path", "").startswith("/rig/")
        for verb in r.methods
    }
    assert routes == set(contract["routes"])
    assert contract["ttl_s"] * 1000 == rig.TTL_MS
    assert set(contract["channels"]) == set(rig.CHANNELS)
    assert {k: set(v) for k, v in contract["actions"].items()} == rig_api.FIELDS
    assert set(rig.SCENARIOS["io"]) == set(rig_io.SCENARIOS)
    assert set(rig.SCENARIOS["video"]) == set(rig_video.SCENARIOS)
    assert h.get("/rig/state?station=ST-03").status_code == 401
    for path in ("state", "report"):
        get(line, route=path, user="reviewer", status=403)
    arm(line, who="reviewer", expect=403)
    get(line, site="BACKUP-OUT", status=422)
    assert get(line)["mode"] == "IDLE"


@pytest.mark.parametrize(
    "override",
    [
        {"channels": 1},
        {"channels": True},
        {"channels": 5},
        {"channels": 3.0},
        {"path": "input.json"},
        {"production_open": True},
        {"revision": False},
        {"station": "SHOP-B"},
        {"action": "BYPASS"},
    ],
)
def test_E02_bounded_http_inputs(line, override):
    env, h = line
    data = dict(action="ARM", station=ST, channels=2, revision=0)
    resp = h.post("/rig/actions", json=data | override, headers=env.headers("lead", key()))
    assert resp.status_code == 422 and get(line)["revision"] == 0


def test_E03_retries_and_wrong_group(line):
    token = key()
    first = arm(line, idem=token)
    assert arm(line, idem=token, rev=0) == first
    arm(line, n=4, idem=token, rev=0, expect=409)
    arm(line, expect=409)
    run(line, "video", "RETRY", expect=422)
    run(line, "io", "FRAME_GAP", expect=422)
    run(line, "video", seconds=5, expect=422)
    run(line, "io", device="COM1", expect=422)
    act(line, "REQUEST", expect=409)
    assert get(line)["revision"] == 1


def test_E04_full_gate_real_scan_and_export(line):
    env, h = line
    b = packet(h, env)
    initial = arm(line, n=3)
    assert initial["blocked"] and initial["mode"] == "CHECKING"
    assert send(h, env, b).json()["code"] == "RIG_BUSY"
    assert get(line, RC)["mode"] == "IDLE"
    failed = run(line, "io", "SCALE_DRIFT")
    assert not failed["io"]["passed"]
    assert run(line, "io", "SCAN_SPLIT")["io"]["passed"]
    failed = run(line, "video", "FOREIGN_FRAME")
    assert not failed["video"]["passed"] and not failed["eligible"]
    assert not run(line, "video")["eligible"]
    act(line, "REQUEST", expect=409)
    assert run(line)["eligible"]
    act(line, "REQUEST")
    act(line, "APPROVE", expect=403)
    assert not act(line, "APPROVE", who="both")["blocked"]
    b.update(command_id=key(), station_version=station(h, env)["station_version"])
    opened = send(h, env, b)
    assert opened.status_code == 202, opened.text
    sid = opened.json()["session_id"]
    wait(h, env, sid)
    stopped = act(line, "STOP", rev=initial["revision"], batch=initial["batch"])
    assert stopped["active"] and stopped["blocked"]
    arm(line, expect=409)
    b.update(command_id=key(), station_version=station(h, env)["station_version"], scan_value="BB-82")
    assert send(h, env, b).json()["code"] == "RIG_BUSY"
    assert command(h, env, sid, "ABORT", reason="simulation").is_success
    packet_out = get(line, route="report")
    pin = packet_out["fingerprint"]
    assert verify(packet_out, pin) == packet_out["sha256"]
    assert len(packet_out["report"]["results"]) == 5
    assert not packet_out["report"]["production_open"] and not packet_out["report"]["field_signed"]
    DEST.mkdir(exist_ok=True, parents=True)
    (DEST / "station.json").write_text(json.dumps(packet_out, ensure_ascii=False, indent=2), "utf8")
    with pytest.raises(Problem):
        verify(packet_out, "0" * 64)
    packet_out["report"]["results"].clear()
    with pytest.raises(Problem):
        verify(packet_out, pin)


def test_E05_cross_batch_stop_rejected(line):
    a = arm(line)
    act(line, "STOP", batch=a["batch"])
    b = arm(line, n=4)
    assert a["batch"] != b["batch"]
    act(line, "STOP", batch=a["batch"], rev=a["revision"], expect=409)
    assert get(line)["mode"] == "CHECKING"


def test_E06_ttl_monotonic_and_boot_scope(line, monkeypatch):
    env, h = line
    approved(line)
    state = get(line)
    b = packet(h, env)
    with monkeypatch.context() as m:
        for t in (state["started"] - 1, state["started"] + rig.TTL_MS, state["started"] + rig.TTL_MS + 1):
            m.setattr(gate, "ticks", lambda t=t: t)
            assert get(line)["mode"] == "EXPIRED"
            assert send(h, env, dict(b, command_id=key())).json()["code"] == "RIG_BUSY"
    monkeypatch.setattr(env.local, "config_hash", "updated")
    assert get(line)["mode"] == "CHANGED"
    assert rig_view(line)["mode"] == "RIG"


def rig_view(line):
    env, h = line
    r = h.get("/lab/device?station=ST-03", headers={"X-Lab-Key": env.session})
    assert r.is_success
    return r.json()["admission"]


def test_E07_simultaneous_approval_is_single_use(line):
    request = pending(line)
    env, h = line
    barrier = Barrier(2, timeout=10)

    def approve():
        barrier.wait()
        return h.post(
            "/rig/actions",
            headers=env.headers("both", key()),
            json=dict(action="APPROVE", station=ST, revision=request["revision"]),
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(approve) for _ in range(2)]
        assert sorted(f.result() for f in futures) == [200, 409]
    assert get(line)["revision"] == request["revision"] + 1


def test_E08_check_stops_without_blocking_supervisor(line, monkeypatch):
    first = arm(line)
    run(line)
    run(line, "video")
    start = Event()
    end = Event()
    original = rig_api.run

    def pause(*args):
        start.set()
        assert end.wait(15)
        return original(*args)

    monkeypatch.setattr(rig_api, "run", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        f = pool.submit(run, line, expect=409)
        try:
            assert start.wait(10)
            assert get(line)["io"] is None
            act(line, "REQUEST", expect=409)
            act(line, "STOP", batch=first["batch"])
        finally:
            end.set()
        assert f.result()["code"] == "STALE_REVISION"
    assert get(line)["mode"] == "STOPPED"


def test_E09_interrupted_retest_revokes_old_success(line, monkeypatch):
    arm(line)
    run(line)

    def fail(*args):
        raise OSError("unavailable")

    monkeypatch.setattr(rig_api, "run", fail)
    assert run(line, expect=409)["code"] == "RECHECK_REQUIRED"
    assert get(line)["io"] is None


def test_E10_shop_pause_stops_only_active_rig(line):
    approved(line)
    assert pilot.shop_toggle(line, False, shop="SHOP-B").is_success
    try:
        assert get(line)["mode"] == "APPROVED"
    finally:
        assert pilot.shop_toggle(line, True, shop="SHOP-B").is_success
    assert pilot.shop_toggle(line, False).is_success
    try:
        assert get(line)["mode"] == "STOPPED" and get(line)["shop_paused"]
        arm(line, expect=503)
    finally:
        assert pilot.shop_toggle(line, True).is_success
    assert not rig_view(line)["allowed"]
    assert get(line, RC)["mode"] == "IDLE"


@pytest.mark.parametrize("change", ["HANDOVER", "ALERT"])
def test_E11_shift_change_revokes_approval(line, change):
    approved(line)
    if change == "HANDOVER":
        shift.act(line, "HANDOVER")
    else:
        shift.begin(line)
    assert get(line)["mode"] == "STOPPED" and get(line)["shift_blocked"]
    arm(line, expect=409)
    if change == "HANDOVER":
        shift.act(line, "CANCEL")
    else:
        shift.check(line)
        shift.act(line, "RESUME", who="both")
    assert not rig_view(line)["allowed"]
    assert arm(line)["mode"] == "CHECKING"


def test_E12_seal_after_revoke(line, monkeypatch):
    env, h = line
    issued = approved(line)
    replay = env.supervisor.replay

    def stop(*args, **kw):
        act(line, "STOP", batch=issued["batch"])
        return replay(*args, **kw)

    monkeypatch.setattr(env.supervisor, "replay", stop)
    eid = make_session(env, h, label="SIM-STOP")
    with transaction(env.edge) as c:
        assert c.execute("select 1 from sealed_manifest where evidence_id=?", (eid,)).fetchone()
    assert get(line)["mode"] == "STOPPED"


def test_E13_changed_measurement_rejects_open_and_export(line):
    env, h = line
    approved(line)
    b = packet(h, env)
    with transaction(env.edge) as c:
        c.execute("update rig_result set body='{}' where station=?", (ST,))
    get(line, route="report", status=409)
    assert send(h, env, b).json()["code"] == "RIG_PROOF"


def test_E14_ledger_head_tamper_is_detected(line):
    env, _ = line
    arm(line)
    with transaction(env.edge) as c:
        event = json.loads(c.execute("select body from rig_event where station=?", (ST,)).fetchone()[0])
        event["actor"] = "both"
        c.execute("update rig_event set body=? where station=?", (gate.encode(event), ST))
    assert get(line, route="report", status=409)["code"] == "RIG_CHAIN"


def test_E15_limited_pilot_cannot_bypass_or_revive(line, monkeypatch):
    def ready(*args):
        return {k: dict(passed=True, simulated=True, metrics={}, summary="fixture") for k in gate.NAMES}

    monkeypatch.setattr(gate, "run_checks", ready)
    pilot.approve(line, limit=2)
    arm(line, site=RC)
    assert pilot.state(line)["mode"] == "STOPPED"
    pilot.act(line, "ARM", limit=1, expected=409)
    run(line, site=RC)
    run(line, "video", site=RC)
    act(line, "REQUEST", site=RC)
    act(line, "APPROVE", site=RC, who="both")
    pilot.scan(line, pilot.reading(line), 409, "PILOT_CLOSED")
    assert pilot.state(line)["mode"] == "STOPPED"

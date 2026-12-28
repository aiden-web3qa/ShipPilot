"""Exercise first-shift isolation, recovery and handover through the actual HTTP routes."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event

import httpx
import pytest

from core.common import Problem, digest
from edge.runtime import transaction
from lab.cluster import temporary
from lab.runtime import laboratory
from lab.server import serve
from pilot import gate, shift_api, watch
from pilot.verify_report import verify
from tests import pilot_admission as pilot
from tests.test_pipeline import make_session, seed, submit
from tests.test_service import key
from tests.test_station import command, packet, send, station, wait

ST = "ST-03"
RC = "RC-02"
DEST = Path(os.environ.get("SHIFT_REPORT", "artifacts/shift"))


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    with (
        temporary() as owner,
        laboratory(owner, tmp_path_factory.mktemp("duty"), pilot=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=45) as h,
    ):
        seed(env, h)
        yield env, h


@pytest.fixture
def line(server):
    # Each test starts a fresh duty journal in the isolated fixture. Business records
    # and signed local material are deliberately not cleaned between tests.
    env, _ = server
    with transaction(env.edge) as c:
        for s in (ST, RC):
            c.execute(
                "update shift_watch set body=?,head=null where station=?", (gate.encode(watch.origin(s)), s)
            )
        c.execute("delete from shift_history")
        c.execute("delete from shift_command")
    return server


def get(line, site=ST, route="state", user="lead", status=200):
    env, h = line
    r = h.get("/shift/" + route, params={"station": site}, headers=env.headers(user))
    assert r.status_code == status, r.text
    return r.json()


def act(line, op, site=ST, who="lead", expect=200, rev=None, idem=None, **kw):
    env, h = line
    rev = get(line, site)["revision"] if rev is None else rev
    r = h.post(
        "/shift/actions",
        json=dict(station=site, action=op, revision=rev, **kw),
        headers=env.headers(who, idem or key()),
    )
    assert r.status_code == expect, r.text
    return r.json()


def begin(line, kind="CAMERA", site=ST):
    assert act(line, "ALERT", site, kind=kind)["blocked"]
    return act(line, "CLAIM", site)


def check(line, scenario="NORMAL", **kw):
    return act(line, "CHECK", scenario=scenario, **kw)


def test_W01_scope_and_contract(line):
    env, h = line
    routes = {
        f"{v} {r.path}"
        for r in env.app.routes
        if getattr(r, "path", "").startswith("/shift/")
        for v in r.methods
    }
    contract = json.loads(Path("contracts/shift.json").read_bytes())
    assert routes == set(contract["routes"])
    assert contract["ttl_s"] * 1000 == watch.TTL_MS
    assert set(contract["kinds"]) == set(watch.ACTIONS)
    assert {k: set(v) for k, v in contract["actions"].items()} == shift_api.FIELDS
    assert h.get("/shift/state?station=ST-03").status_code == 401
    for path in ("state", "report", "chain"):
        get(line, route=path, user="reviewer", status=403)
    get(line, site="WH2", status=422)
    act(line, "ALERT", kind="UNKNOWN", expect=422)
    act(line, "ALERT", kind="CAMERA", production_open=True, expect=422)
    act(line, "HANDOVER", rev=True, expect=422)
    act(line, "ALERT", who="reviewer", kind="CAMERA", expect=403)
    assert get(line)["revision"] == 0


def test_W02_retry_aggregate_and_stale_revision(line):
    token = key()
    a = act(line, "ALERT", kind="CAMERA", idem=token)
    assert act(line, "ALERT", kind="CAMERA", rev=0, idem=token) == a
    act(line, "ALERT", kind="BACKLOG", idem=token, expect=409)
    act(line, "CLAIM", rev=0, expect=409)
    act(line, "ALERT", kind="BINDING", expect=409)
    b = act(line, "ALERT", who="both", kind="CAMERA")
    assert b["incident"]["at"] == a["incident"]["at"] and b["incident"]["times"] == 2
    assert get(line, RC)["blocked"] is False


def test_W03_claim_independence_and_retest(line):
    act(line, "ALERT", kind="BINDING")
    act(line, "CLAIM", who="both", expect=403)
    act(line, "CLAIM")
    check(line, who="both", expect=403)
    check(line, scenario="LOW_DISK", expect=422)
    fail = check(line, "MISBIND")
    assert not fail["incident"]["check"]["passed"] and fail["blocked"]
    act(line, "RESUME", who="both", expect=409)
    good = check(line)
    assert good["incident"]["check"]["metrics"]["verified_files"] == 4
    act(line, "RESUME", expect=403)
    assert not act(line, "RESUME", who="both")["blocked"]
    report = get(line, route="report")
    assert verify(report, report["fingerprint"]) == report["sha256"]
    assert [
        r["info"]["result"]["passed"] for r in report["report"]["events"] if r["action"] == "CHECK"
    ] == [False, True]
    DEST.mkdir(parents=True, exist_ok=True)
    (DEST / "watch.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf8")
    with pytest.raises(Problem):
        verify(report, "0" * 64)
    report["report"]["events"][0]["actor"] = "both"
    with pytest.raises(Problem):
        verify(report, report["fingerprint"])


def test_W04_check_lifetime_and_clock_reversal(line, monkeypatch):
    begin(line)
    until = check(line)["incident"]["until"]
    for t in (until, until + 1, until - watch.TTL_MS - 1):
        monkeypatch.setattr(gate, "ticks", lambda t=t: t)
        assert get(line)["incident"]["remaining_s"] == 0
        act(line, "RESUME", who="both", expect=409)


def test_W05_expired_retest_after_config_change(line, monkeypatch):
    env, _ = line
    begin(line)
    check(line)
    monkeypatch.setattr(env.local, "config_hash", "changed")
    assert act(line, "RESUME", who="both", expect=409)["code"] == "SHIFT_CHANGED"


def test_W06_stale_check_cannot_clear_a_second_alert(line, monkeypatch):
    begin(line)
    check(line)
    pause = Event()
    finish = Event()
    original = watch.run

    def slow(*args):
        pause.set()
        assert finish.wait(15)
        return original(*args)

    monkeypatch.setattr(watch, "run", slow)
    with ThreadPoolExecutor(max_workers=1) as pool:
        f = pool.submit(check, line, expect=409)
        try:
            assert pause.wait(12)
            assert get(line)["incident"]["check"] is None
            act(line, "RESUME", who="both", expect=409)
            act(line, "ALERT", kind="CAMERA")
        finally:
            finish.set()
        assert f.result()["code"] == "STALE_REVISION"
    assert get(line)["incident"]["times"] == 2 and get(line)["incident"]["check"] is None


def test_W07_interrupted_recheck_forgets_previous_pass(line, monkeypatch):
    begin(line)
    check(line)

    def failure(*args):
        raise OSError("simulation")

    monkeypatch.setattr(watch, "run", failure)
    check(line, expect=409)
    act(line, "RESUME", who="both", expect=409)
    assert get(line)["incident"]["check"] is None


def test_W08_handover_cancel_accept_and_new_owner(line):
    begin(line)
    check(line)
    act(line, "HANDOVER", who="both", expect=403)
    assert act(line, "HANDOVER")["handover"]["to"] == "both"
    act(line, "ACCEPT", expect=403)
    check(line, expect=409)
    act(line, "CANCEL", who="both", expect=403)
    assert act(line, "CANCEL")["incident"]["check"] is None
    act(line, "HANDOVER")
    act(line, "ALERT", who="both", kind="CAMERA")
    result = act(line, "ACCEPT", who="both")
    assert result["owner"] == "both" and result["incident"]["claimed"] is None
    act(line, "CLAIM", expect=403)
    act(line, "CLAIM", who="both")
    check(line, who="both")
    assert not act(line, "RESUME")["blocked"]


def test_W09_concurrent_handover_single_winner(line):
    env, h = line
    barrier = Barrier(2, timeout=15)

    def dispatch():
        barrier.wait()
        return h.post(
            "/shift/actions",
            headers=env.headers("lead", key()),
            json=dict(action="HANDOVER", station=ST, revision=0),
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(dispatch) for _ in range(2)]
        assert sorted(f.result() for f in futures) == [200, 409]
    assert get(line)["revision"] == 1
    assert not act(line, "ACCEPT", who="both")["blocked"]


def test_W10_backlog_replay_before_resume(line):
    begin(line, "BACKLOG")
    assert not check(line, "WRONG_RECEIPT")["incident"]["check"]["passed"]
    act(line, "RESUME", who="both", expect=409)
    result = check(line)["incident"]["check"]
    assert result["passed"] and result["metrics"]["verified"] == 1516
    assert not act(line, "RESUME", who="both")["blocked"]


def test_W11_hold_actual_scan_and_busy_queue(line):
    env, h = line
    b = packet(h, env)
    sid = send(h, env, b).json()["session_id"]
    wait(h, env, sid)
    state = begin(line)
    assert state["snapshot"]["active"] == 1 and len(state["incident"]["affected"]) >= 1
    act(line, "HANDOVER", expect=409)
    check(line, expect=409)
    fresh = dict(
        b, scan_value="AA-090", command_id=key(), station_version=station(h, env)["station_version"]
    )
    refused = send(h, env, fresh)
    assert refused.status_code == 409 and refused.json()["code"] == "SHIFT_BUSY"
    assert not get(line)["snapshot"]["waiting"]
    assert command(h, env, sid, "ABORT", reason="simulation").is_success
    fresh.update(command_id=key(), station_version=station(h, env)["station_version"])
    assert send(h, env, fresh).json()["code"] == "SHIFT_BUSY"
    assert get(line, RC)["blocked"] is False


def test_W12_pause_during_capture_receipt_and_reconciliation(line, monkeypatch):
    env, h = line
    replay = env.supervisor.replay

    def pause(*a, **kw):
        begin(line)
        return replay(*a, **kw)

    monkeypatch.setattr(env.supervisor, "replay", pause)
    eid = make_session(env, h, label="WATCH-02")
    assert get(line)["snapshot"]["pending"] == 1
    check(line)
    assert act(line, "RESUME", who="both", expect=409)["code"] == "RECONCILE_FIRST"
    submit(env, h, eid)
    snap = get(line)["snapshot"]
    assert snap["pending"] == 0 and snap["verified"] == 1
    assert not act(line, "RESUME", who="both")["blocked"]
    with transaction(env.edge) as c:
        original = c.execute("select packet from trusted_receipt where evidence_id=?", (eid,)).fetchone()[0]
        bad = json.loads(original)
        bad["body"]["evidence_id"] = key()
        c.execute("update trusted_receipt set packet=? where evidence_id=?", (json.dumps(bad), eid))
        mismatch = watch.snapshot(env, c, ST)
        assert mismatch["verified"] == 0 and mismatch["discrepancies"] == [eid]
        c.execute("update trusted_receipt set packet=? where evidence_id=?", (original, eid))


def test_W13_shop_pause_retains_alert_and_blocks_resume(line):
    assert pilot.shop_toggle(line, False).is_success
    try:
        assert act(line, "ALERT", kind="CAMERA")["blocked"]
        act(line, "CLAIM", expect=503)
    finally:
        assert pilot.shop_toggle(line, True).is_success
    assert get(line)["blocked"] and not get(line)["snapshot"]["shop_paused"]


def test_W14_shift_history_tamper_stops_open(line):
    env, h = line
    b = packet(h, env)
    begin(line)
    with transaction(env.edge) as c:
        body = c.execute("select body from shift_history where station=? and revision=1", (ST,)).fetchone()[
            0
        ]
        event = json.loads(body)
        event["actor"] = "both"
        c.execute(
            "update shift_history set body=? where station=? and revision=1", (gate.encode(event), ST)
        )
    get(line, status=409)
    assert send(h, env, b).json()["code"] == "SHIFT_CHAIN"


def test_W15_stop_limited_batch_no_auto_reopen(line, monkeypatch):
    def ready(*args):
        return {k: dict(passed=True, simulated=True, metrics={}, summary="test") for k in gate.NAMES}

    monkeypatch.setattr(gate, "run_checks", ready)
    pilot.approve(line, 2)
    begin(line, site=RC)
    assert pilot.state(line)["mode"] == "STOPPED"
    pilot.act(line, "ARM", limit=1, expected=409)
    pilot.scan(line, pilot.reading(line), 409, "SHIFT_BUSY")
    check(line, site=RC)
    assert not act(line, "RESUME", RC, who="both")["blocked"]
    pilot.scan(line, pilot.reading(line), 409, "PILOT_CLOSED")
    assert pilot.state(line)["mode"] == "STOPPED"


def test_W16_archive_pin_and_isolation(line, tmp_path, monkeypatch):
    existing = get(line, route="chain")
    assert len(existing["steps"]) == 7 and existing["simulated"] and not existing["production_open"]
    existing.update(run_id=key())
    existing.pop("sha256")
    existing["sha256"] = digest(existing)
    changed = tmp_path / "altered.json"
    changed.write_text(json.dumps(existing), "utf8")
    monkeypatch.setattr(shift_api, "ARCHIVE", changed)
    get(line, route="chain", status=409)
    assert get(line)["revision"] == 0


def test_W17_last_event_change_invalidates_export(line):
    env, _ = line
    act(line, "HANDOVER")
    with transaction(env.edge) as c:
        raw = c.execute("select body from shift_history where station=? and revision=1", (ST,)).fetchone()
        event = json.loads(raw[0])
        event["actor"] = "both"
        c.execute(
            "update shift_history set body=? where station=? and revision=1", (gate.encode(event), ST)
        )
    get(line, route="report", status=409)


def test_W18_controlled_queue_retains_prior_ticket(line):
    env, h = line
    b = packet(h, env)
    sid = send(h, env, b).json()["session_id"]
    wait(h, env, sid)
    b.update(scan_value="AA-056", command_id=key(), station_version=station(h, env)["station_version"])
    assert send(h, env, b).json()["outcome"] == "WAITING"
    begin(line)
    assert command(h, env, sid, "ABORT", reason="simulation").is_success
    assert get(line)["snapshot"]["waiting"] == 1
    with transaction(env.edge) as c:
        ref = c.execute(
            "select scan_id from scan_inbox where station=? and state='WAITING'", (ST,)
        ).fetchone()[0]
    args = dict(
        command_id=key(),
        station_version=station(h, env)["station_version"],
        shift_ticket_id=b["shift_ticket_id"],
        confirmed_ticket=b["local_ticket_id"],
    )
    res = send(h, env, args, path="/edge/v1/scans/" + ref + "/accept")
    assert res.status_code == 409 and res.json()["code"] == "SHIFT_BUSY", res.text
    assert get(line)["snapshot"]["waiting"] == 1


def test_W19_last_pilot_event_change_invalidates_export(line):
    env, h = line
    pilot.act(line, "STOP")
    with transaction(env.edge) as c:
        raw = c.execute(
            "select body from pilot_event where station=? order by revision desc limit 1", (RC,)
        ).fetchone()
        event = json.loads(raw[0])
        event["actor"] = "both"
        c.execute(
            "update pilot_event set body=? where station=? and revision=?",
            (gate.encode(event), RC, event["revision"]),
        )
    try:
        r = h.get("/pilot/report", params={"station": RC}, headers=env.headers("lead"))
        assert r.status_code == 409
    finally:
        with transaction(env.edge) as c:
            c.execute(
                "update pilot_event set body=? where station=? and revision=?",
                (raw[0], RC, event["revision"]),
            )


def test_W20_offline_or_low_disk_cannot_resume(line, monkeypatch):
    env, _ = line
    begin(line)
    check(line)
    env.supervisor.offline.add(ST)
    try:
        act(line, "RESUME", who="both", expect=409)
    finally:
        env.supervisor.offline.remove(ST)
    monkeypatch.setattr(env.supervisor, "simulated_usage", 96)
    assert "DISK_LOW" in get(line)["snapshot"]["problems"]
    act(line, "RESUME", who="both", expect=409)
    monkeypatch.setattr(env.supervisor, "simulated_usage", None)
    assert not act(line, "RESUME", who="both")["blocked"]

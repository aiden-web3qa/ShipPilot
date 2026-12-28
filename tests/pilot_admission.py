"""Exercise the pilot gate against the real local scan endpoint, without relying on archived drills."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import httpx
import pytest

from edge.runtime import transaction
from lab.cluster import temporary
from lab.runtime import laboratory
from lab.server import serve
from pilot import gate
from tests.test_pipeline import make_session, seed
from tests.test_service import key

SITE = "RC-02"


@pytest.fixture(scope="module")
def lab(tmp_path_factory):
    with (
        temporary() as owner,
        laboratory(owner, tmp_path_factory.mktemp("admission"), pilot=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=30) as h,
    ):
        seed(env, h)
        yield env, h


def state(line, station=SITE):
    env, h = line
    r = h.get("/pilot/state", params={"station": station}, headers=env.headers("lead"))
    assert r.status_code == 200, r.text
    return r.json()


def act(line, op, *, revision=None, who="lead", idem=None, expected=200, **params):
    env, h = line
    rev = state(line)["revision"] if revision is None else revision
    body = dict(action=op, station=SITE, revision=rev, **params)
    r = h.post("/pilot/actions", json=body, headers=env.headers(who, idem or key()))
    assert r.status_code == expected, r.text
    return r.json()


@pytest.fixture
def line(lab, monkeypatch):
    # Only the sensor/archival checks are substituted. The approval, scan and capture paths are real.
    def ready(station, body):
        assert station == SITE and body["group"] == "all" and body["scenario"] == "NORMAL"
        return {k: dict(passed=True, simulated=True, metrics={}, summary="fixture") for k in gate.NAMES}

    monkeypatch.setattr(gate, "run_checks", ready)
    if state(lab)["mode"] not in ("TRAINING", "STOPPED"):
        act(lab, "STOP")
    return lab


def pending(line, limit=1):
    act(line, "ARM", limit=limit)
    checked = act(line, "CHECK", group="all", scenario="NORMAL")
    assert checked["eligible"] and not checked["blockers"]
    return act(line, "REQUEST")


def approve(line, limit=1):
    request = pending(line, limit)
    result = act(line, "APPROVE", who="both")
    assert result["mode"] == "LIMITED" and result["batch"] == request["batch"]
    assert result["used"] == 0 and not result["field_signed"] and not result["production_open"]
    return result


def reading(line):
    env, h = line
    r = h.post("/v1/shifts", headers=env.headers("receiver", key(), SITE), json=env.shift_body(SITE))
    assert r.status_code == 201, r.text
    ticket = r.json()["body"]["shift_ticket_id"]
    info = h.get("/edge/v1/station", headers=env.headers("receiver", None, SITE))
    assert info.status_code == 200, info.text
    return dict(
        command_id=key(),
        station_version=info.json()["station_version"],
        shift_ticket_id=ticket,
        scan_value="IN-9016",
        source="GUN",
        purpose="RETURN",
        unreadable_reason=None,
        local_ticket_id="IN-PILOT",
    )


def scan(line, body, status, code):
    env, h = line
    response = h.post(
        "/edge/v1/scans",
        json=body,
        headers={**env.local_headers(SITE), "Idempotency-Key": body["command_id"]},
    )
    assert response.status_code == status, response.text
    assert response.json()["code"] == code, response.text


def counts(line):
    env, _ = line
    with transaction(env.edge) as c:
        return tuple(
            c.execute(q, (SITE,)).fetchone()[0]
            for q in (
                "select count(*) from local_session where station=?",
                "select count(*) from scan_inbox where station=?",
                "select revision from station_state where station=?",
                "select count(*) from pilot_event where station=?",
            )
        )


def test_H08_return_only_one_start_and_exhaustion(line):
    env, h = line
    authorized = approve(line)
    assert state(line, "ST-03")["mode"] == "TRAINING"
    shipment = make_session(env, h, "ST-03", label="OUT-ONLY")
    assert shipment and state(line)["revision"] == authorized["revision"] and state(line)["used"] == 0
    eid = make_session(env, h, SITE, label="IN-PILOT-01", unpack=True)
    closed = state(line)
    assert closed["mode"] == "EXHAUSTED" and closed["used"] == 1
    with transaction(env.edge) as c:
        r = c.execute(
            "select station,session_id,state from local_session where evidence_id=?", (eid,)
        ).fetchone()
        assert r["station"] == SITE and r["state"] == "SEALED"
        assert closed["recent"][0]["info"] == dict(
            session=r["session_id"], batch=authorized["batch"], ordinal=1
        )
    assert not state(line, "ST-03")["used"]
    attempt = reading(line)
    before = counts(line)
    scan(line, attempt, 409, "PILOT_CLOSED")
    assert counts(line) == before
    assert state(line)["revision"] == closed["revision"]


def test_H08_stop_preserves_active_recording_and_prevents_rearm(line, monkeypatch):
    env, h = line
    approve(line, 2)
    original = env.supervisor.replay

    def stop_during_recording(*args, **kwargs):
        current = state(line)
        assert current["used"] == 1 and current["mode"] == "LIMITED"
        stopped = act(line, "STOP")
        assert stopped["mode"] == "STOPPED" and stopped["used"] == 1
        assert act(line, "ARM", limit=2, expected=409)["code"] == "WAIT_SEAL"
        return original(*args, **kwargs)

    monkeypatch.setattr(env.supervisor, "replay", stop_during_recording)
    eid = make_session(env, h, SITE, label="IN-PILOT-02", unpack=True)
    with transaction(env.edge) as c:
        assert c.execute("select 1 from sealed_manifest where evidence_id=?", (eid,)).fetchone()
    scan(line, reading(line), 409, "PILOT_CLOSED")
    assert state(line)["mode"] == "STOPPED"


def test_H08_expired_and_monotonic_reversal_reject_scan(line, monkeypatch):
    active = approve(line)
    attempt = reading(line)
    before = counts(line)
    end = active["expires_ms"]
    monkeypatch.setattr(gate, "ticks", lambda: end - 900001)
    scan(line, attempt, 409, "PILOT_EXPIRED")
    monkeypatch.setattr(gate, "ticks", lambda: end)
    assert state(line)["mode"] == "EXPIRED"
    scan(line, attempt, 409, "PILOT_EXPIRED")
    assert counts(line) == before and state(line)["used"] == 0
    assert act(line, "ARM", limit=2)["mode"] == "CHECKING"
    scan(line, attempt, 409, "PILOT_CLOSED")


def test_H08_scope_and_independent_request(line, monkeypatch):
    env, _ = line
    assert act(line, "ARM", who="receiver", limit=1, expected=403)["code"]
    assert act(line, "ARM", who="otherTenant", limit=1, expected=404)["code"]
    for limit in (True, 0, 6):
        assert act(line, "ARM", limit=limit, expected=422)["code"] == "LIMIT"
    checking = act(line, "ARM", limit=1)
    assert not checking["eligible"]
    assert act(line, "REQUEST", expected=409)["code"] == "NOT_READY"
    request = pending(line)
    assert act(line, "APPROVE", expected=403)["code"] == "INDEPENDENT_APPROVAL"
    with monkeypatch.context() as scope:
        scope.setattr(env.local, "config_hash", "0" * 64)
        assert act(line, "APPROVE", who="both", expected=409)["code"] == "PILOT_SCOPE"
    assert state(line)["revision"] == request["revision"]
    approved = act(line, "APPROVE", who="both")
    attempt = reading(line)
    with monkeypatch.context() as scope:
        scope.setattr(env, "boot", key())
        scan(line, attempt, 409, "PILOT_SCOPE")
    assert state(line)["revision"] == approved["revision"] and state(line)["used"] == 0


def test_H08_concurrent_approval_idempotent_replay_not_reopening(line):
    env, h = line
    request = pending(line)
    payload = dict(action="APPROVE", station=SITE, revision=request["revision"])
    sync = Barrier(2, timeout=8)

    def choose(token):
        sync.wait()
        return token, h.post("/pilot/actions", json=payload, headers=env.headers("both", token))

    with ThreadPoolExecutor(2) as workers:
        results = list(workers.map(choose, [key(), key()]))
    assert sorted(r.status_code for _, r in results) == [200, 409]
    assert next(r for _, r in results if r.status_code == 409).json()["code"] == "STALE_REVISION"
    token, approved = next((t, r.json()) for t, r in results if r.status_code == 200)
    assert approved["revision"] == request["revision"] + 1
    stopped = act(line, "STOP")
    assert act(line, "APPROVE", revision=request["revision"], who="both", idem=token) == approved
    assert act(line, "STOP", who="both", idem=token, expected=409)["code"] == "KEY_REUSED"
    assert state(line) == stopped
    scan(line, reading(line), 409, "PILOT_CLOSED")


def test_H08_failed_scan_rolls_back_quota_and_station_version(line, monkeypatch):
    env, _ = line
    approved = approve(line)
    attempt = reading(line)
    before = counts(line)
    original = env.supervisor.pilot_admission
    entered = []

    def fail_after_quota(c, station, actor, sid):
        original(c, station, actor, sid)
        entered.append(gate.read(c, SITE)["mode"])
        raise OSError("simulated storage write interruption")

    with monkeypatch.context() as fault:
        fault.setattr(env.supervisor, "pilot_admission", fail_after_quota)
        scan(line, attempt, 503, "LOCAL_UNAVAILABLE")
    assert entered == ["EXHAUSTED"] and counts(line) == before
    after = state(line)
    assert after["revision"] == approved["revision"] and after["used"] == 0
    assert after["mode"] == "LIMITED"


def test_H08_recheck_interrupt_drops_old_approval(line, monkeypatch):
    from threading import Event

    on = Event()
    resume = Event()
    act(line, "ARM", limit=2)
    ready = act(line, "CHECK", group="all", scenario="NORMAL")

    def fail(*args):
        on.set()
        if not resume.wait(10):
            raise TimeoutError("interrupted")
        raise OSError("device gone")

    monkeypatch.setattr(gate, "run_checks", fail)
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(act, line, "CHECK", group="equipment", scenario="NORMAL", expected=409)
        try:
            assert on.wait(10)
            assert (
                act(line, "REQUEST", revision=ready["revision"], expected=409)["code"] == "STALE_REVISION"
            )
            assert act(line, "REQUEST", expected=409)["code"] == "NOT_READY"
        finally:
            resume.set()
        assert job.result()["code"] == "RECHECK_REQUIRED"
    assert state(line)["blockers"] == ["H01", "H02"]
    assert act(line, "REQUEST", expected=409)["code"] == "NOT_READY"


def test_H08_stop_requires_same_batch_after_revision_change(line):
    initial = act(line, "ARM", limit=3)
    act(line, "CHECK", group="all", scenario="NORMAL")
    assert act(line, "STOP", revision=initial["revision"], batch=initial["batch"])["mode"] == "STOPPED"
    new = act(line, "ARM", limit=1)
    assert (
        act(line, "STOP", revision=initial["revision"], batch=initial["batch"], expected=409)["code"]
        == "STALE_REVISION"
    )
    assert state(line)["batch"] == new["batch"] and state(line)["mode"] == "CHECKING"


def test_H08_export_chain_and_pin(line):
    from copy import deepcopy

    from cryptography.exceptions import InvalidSignature

    from core.common import Problem
    from pilot.verify_report import verify

    env, h = line
    approve(line)
    data = h.get("/pilot/report", params={"station": SITE}, headers=env.headers("lead")).json()
    pin = data["fingerprint"]
    assert verify(data, pin) == data["sha256"]
    with pytest.raises(Problem, match="UNTRUSTED_KEY"):
        verify(data, "0" * 64)
    broken = deepcopy(data)
    broken["report"]["production_open"] = True
    with pytest.raises(Problem, match="DIGEST"):
        verify(broken, pin)
    broken["sha256"] = gate.digest(broken["report"])
    with pytest.raises(InvalidSignature):
        verify(broken, pin)
    with pytest.raises(Problem, match="PILOT_CHAIN"):
        with transaction(env.edge) as c:
            c.execute("delete from pilot_event where station=? and revision=1", (SITE,))
            gate.view(c, gate.read(c, SITE))
    assert state(line)["mode"] == "LIMITED"
    assert (
        h.get("/pilot/report", params={"station": SITE}, headers=env.headers("reviewer")).status_code == 403
    )


def test_H08_parameters_and_expired_trial(line, monkeypatch):
    act(line, "ARM", limit=2)
    for options in (
        {"free_gb": True},
        {"review_per_hour": -1},
        {"uplink_mbps": 101},
        {"orders_per_hour": 0},
        {"shop": "B"},
    ):
        act(line, "CHECK", group="capacity", scenario="NORMAL", options=options, expected=422)
    before = state(line)
    original = gate.ticks()
    monkeypatch.setattr(gate, "ticks", lambda: original)
    view = act(line, "VIEW", who="reviewer", participant=10)
    monkeypatch.setattr(gate, "ticks", lambda: original + 120000)
    assert (
        act(
            line,
            "ANSWER",
            who="reviewer",
            expected=409,
            participant=10,
            token=view["token"],
            topic="WEIGHT",
            delta=50,
            basis="NET",
        )["code"]
        == "TRIAL_EXPIRED"
    )
    assert state(line)["reading"] == before["reading"]
    assert act(line, "VIEW", who="reviewer", participant=10)["token"] != view["token"]


def shop_toggle(line, enable, shop="SHOP-A", version=None):
    env, h = line
    auth = {"X-Lab-Key": env.session}
    if version is None:
        current = h.get("/lab/ops", headers=auth).json()["gates"]
        version = next(g["revision"] for g in current if g["shop_id"] == shop)
    return h.post(
        "/lab/gates",
        headers=auth,
        json=dict(shop=shop, version=version, enable=enable, reason="local gate acceptance"),
    )


def test_H08_shop_pause_cancels_limits_and_blocks_stale_permits(line):
    from tests.test_station import command, packet, send, wait

    env, h = line
    approved = approve(line, 2)
    outgoing = packet(h, env)
    incoming = reading(line)
    # A stale console command and a successful change for another shop must not close A.
    assert shop_toggle(line, False, version=0).status_code == 409
    assert shop_toggle(line, False, shop="SHOP-B").is_success
    assert state(line)["revision"] == approved["revision"]
    assert shop_toggle(line, True, shop="SHOP-B").is_success
    assert shop_toggle(line, False).is_success
    try:
        assert state(line)["mode"] == state(line, "ST-03")["mode"] == "STOPPED"
        scan(line, incoming, 409, "PILOT_CLOSED")
        assert send(h, env, outgoing).status_code == 409
        assert act(line, "ARM", limit=1, expected=503)["code"] == "GATE_CLOSED"
        act(line, "STOP", who="reviewer", expected=403)
        act(line, "STOP", who="otherTenant", expected=404)
        token = key()
        args = dict(batch=approved["batch"], revision=approved["revision"], idem=token)
        stopped = act(line, "STOP", **args)
        assert stopped["mode"] == "STOPPED" and act(line, "STOP", **args) == stopped
        no_key = h.post(
            "/pilot/actions",
            json={"action": "STOP", "station": SITE, "revision": stopped["revision"]},
            headers=env.headers("lead"),
        )
        assert no_key.status_code == 422
    finally:
        assert shop_toggle(line, True).is_success
    assert state(line)["mode"] == "STOPPED"
    assert state(line, "ST-03")["mode"] == "TRAINING"
    scan(line, incoming, 409, "PILOT_CLOSED")
    opened = send(h, env, outgoing)
    assert opened.status_code == 202, opened.text
    sid = opened.json()["session_id"]
    wait(h, env, sid)
    assert command(h, env, sid, "ABORT", reason="training").is_success


def test_H08_shop_pause_serializes_with_approval_and_preserves_capture(line, monkeypatch):
    env, h = line
    request = pending(line, 2)
    start = Barrier(2, timeout=10)

    def approve_pending():
        start.wait()
        return h.post(
            "/pilot/actions",
            headers=env.headers("both", key()),
            json=dict(action="APPROVE", station=SITE, revision=request["revision"]),
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        work = pool.submit(approve_pending)
        start.wait()
        assert shop_toggle(line, False).is_success
        assert work.result().status_code in (200, 409, 503)
    assert state(line)["mode"] == "STOPPED"
    assert shop_toggle(line, True).is_success
    assert state(line)["mode"] == "STOPPED"
    approve(line, 2)
    original = env.supervisor.replay

    def pause_recording(*args, **kw):
        if state(line)["mode"] == "LIMITED":
            assert shop_toggle(line, False).is_success
            assert state(line)["mode"] == "STOPPED" and state(line)["used"] == 1
        return original(*args, **kw)

    monkeypatch.setattr(env.supervisor, "replay", pause_recording)
    try:
        eid = make_session(env, h, SITE, label="PILOT-PAUSE-01", unpack=True)
        with transaction(env.edge) as c:
            assert c.execute("select 1 from sealed_manifest where evidence_id=?", (eid,)).fetchone()
    finally:
        assert shop_toggle(line, True).is_success
    assert state(line)["mode"] == "STOPPED"
    scan(line, reading(line), 409, "PILOT_CLOSED")

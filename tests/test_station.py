import time

import pytest

from edge.db import connect
from tests.test_permissions import shift
from tests.test_service import key


# The D04 recovery fixture intentionally retains a frozen pending transfer.
# Start a clean workstation. Never clear a recovery marker to get a green run.
@pytest.fixture(scope="module")
def env(tmp_path_factory):
    from lab.cluster import temporary
    from lab.runtime import laboratory

    with temporary() as owner, laboratory(owner, tmp_path_factory.mktemp("clean_station")) as kit:
        yield kit


@pytest.fixture(scope="module")
def http(env):
    import httpx

    from lab.server import serve

    with serve(env.app) as url, httpx.Client(base_url=url, trust_env=False, timeout=15) as client:
        yield client


def station(http, env):
    r = http.get("/edge/v1/station", headers=env.headers("picker", None, "ST-03"))
    assert r.status_code == 200, r.text
    return r.json()


def packet(http, env):
    ticket = shift(env, http)["body"]["shift_ticket_id"]
    st = station(http, env)
    return dict(
        command_id=key(),
        station_version=st["station_version"],
        shift_ticket_id=ticket,
        source="GUN",
        purpose="SHIPMENT",
        scan_value="AA-081",
        unreadable_reason=None,
        local_ticket_id="A-1",
    )


def send(http, env, data, path="/edge/v1/scans", paired=False):
    return http.post(
        path,
        headers={**env.local_headers("ST-03", paired), "Idempotency-Key": data["command_id"]},
        json=data,
    )


def read(http, env, sid):
    r = http.get("/edge/v1/sessions/" + sid, headers=env.local_headers("ST-03"))
    assert r.is_success, r.text
    return r.json()


def wait(http, env, sid, wanted="RECORDING"):
    until = time.monotonic() + 6
    while time.monotonic() < until:
        r = read(http, env, sid)
        if r["state"] == wanted:
            return r
        time.sleep(0.05)
    raise AssertionError(r)


def command(http, env, sid, cmd, **data):
    st = station(http, env)
    session = read(http, env, sid)
    body = dict(
        command_id=key(),
        session_version=session["session_version"],
        controller_epoch=st["controller_epoch"],
        shift_ticket_id=env.local.gates["DEMO", "ST-03"].body["shift_ticket_id"],
        action=cmd,
        **data,
    )
    return send(http, env, body, "/edge/v1/sessions/" + sid + "/commands")


def test_D08_single_owner_restart_and_ambiguous_camera(env, tmp_path):
    from edge.db import migrate
    from edge.status import StationState
    from edge.supervisor import Supervisor

    path = tmp_path / "demo.db"
    migrate(path)
    local = StationState(path, key(), env.ticket_key, env.config_hash)
    one = Supervisor(local)
    import subprocess
    import sys

    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "from edge.devices.control import Owner;from pathlib import Path;import sys;Owner(Path(sys.argv[1]))",
            str(path.with_suffix(".owner")),
        ],
        capture_output=True,
        timeout=12,
    )
    assert probe.returncode and b"station already owned" in probe.stderr
    try:
        with pytest.raises(RuntimeError):
            Supervisor(local)
        current = one.epoch("ST-03")
        assert not one.check("ST-03", "swap")["issues"]
        assert "CAMERA_ID" in one.check("ST-03", "ambiguous")["issues"]
        assert "CAMERA_ID" in one.problems("ST-03")
        with connect(path) as c:
            c.execute("insert into local_session values('DEMO','s','ST-03','e','t','old',1,1,'STARTING')")
    finally:
        one.close()
    two = Supervisor(StationState(path, key(), env.ticket_key, env.config_hash))
    try:
        assert two.epoch("ST-03") == current + 1
        assert "RECOVERY_REQUIRED" in two.problems("ST-03")
        assert not two.first("s", current, 1, 1, 1)
    finally:
        two.close()


@pytest.mark.parametrize("fault", ["disk", "main", "scale", "gun", "side"])
def test_D08_block_until_verified(env, http, fault):
    sv = env.supervisor
    try:
        assert sv.check("ST-03", fault)["issues"]
        b = packet(http, env)
        assert station(http, env)["state"] == "PAUSED"
        assert send(http, env, b).status_code == 409
    finally:
        assert not sv.check("ST-03")["issues"]
    assert station(http, env)["state"] == "READY"


def test_D09_idempotency_waiting_and_epoch(env, http):
    b = packet(http, env)
    a = send(http, env, b)
    assert a.status_code == 202, a.text
    sid = a.json()["session_id"]
    assert send(http, env, b).json() == a.json()
    assert send(http, env, dict(b, scan_value="B")).status_code == 409
    r = wait(http, env, sid)
    assert not env.supervisor.first(sid, 99999, 1, 1, 1)
    assert not env.supervisor.first(sid, station(http, env)["controller_epoch"], 1, 1, 1)
    assert all(x["writing"] for x in r["views"])
    b.update(command_id=key(), station_version=station(http, env)["station_version"])
    assert send(http, env, b).json()["outcome"] == "DUPLICATE"
    b.update(
        command_id=key(),
        station_version=station(http, env)["station_version"],
        scan_value="BB-82",
        local_ticket_id="B-2",
        source="PAIRED",
    )
    assert send(http, env, b).status_code == 403
    waiting = send(http, env, b, paired=True).json()
    assert waiting["outcome"] == "WAITING" and not waiting["session_id"]
    assert command(http, env, sid, "ABORT", reason="test").status_code == 202
    st = station(http, env)
    assert not st["active_session_id"] and waiting["scan_id"] in st["pending_scan_ids"]
    accept = dict(
        station_version=st["station_version"],
        command_id=key(),
        confirmed_ticket="wrong",
        shift_ticket_id=b["shift_ticket_id"],
    )
    path = "/edge/v1/scans/" + waiting["scan_id"] + "/accept"
    assert send(http, env, accept, path).status_code == 409
    accept.update(confirmed_ticket="B-2", command_id=key())
    out = send(http, env, accept, path)
    assert out.status_code == 202, out.text
    sid2 = out.json()["session_id"]
    assert sid != sid2 and wait(http, env, sid2)
    assert command(http, env, sid2, "ABORT", reason="end").is_success


def test_D09_two_clients_race(env, http):
    from concurrent.futures import ThreadPoolExecutor

    a = packet(http, env)
    b = dict(a, source="PAIRED", scan_value="BB", command_id=key(), local_ticket_id="B")
    with ThreadPoolExecutor(max_workers=2) as ex:
        replies = list(ex.map(lambda x: send(http, env, x, paired=x["source"] == "PAIRED"), (a, b)))
    assert sorted(r.status_code for r in replies) == [202, 409]
    sid = station(http, env)["active_session_id"]
    wrong = (a, b)[0 if replies[0].status_code == 409 else 1]
    wrong["station_version"] = station(http, env)["station_version"]
    assert send(http, env, wrong, paired=wrong["source"] == "PAIRED").json()["outcome"] == "WAITING"
    assert wait(http, env, sid)
    assert command(http, env, sid, "ABORT", reason="reset").is_success


def test_D11_full_tare_and_media(env, http):
    first = send(http, env, packet(http, env)).json()
    sid = first["session_id"]
    wait(http, env, sid)
    sv = env.supervisor
    sv.replay(sid, "standard")
    assert read(http, env, sid)["locked_g"] == 2280
    for i, (ice, expected) in enumerate(((300, 1800), (None, None), (0, 2100))):
        r = command(
            http,
            env,
            sid,
            "SET_TARE",
            packaging_g=180,
            ice_g=ice,
            other_tare_g=0,
            tare_record_id="record" + str(i),
        )
        assert r.is_success, r.text
        assert read(http, env, sid)["net_g"] == expected
    current = read(http, env, sid)["weight_version"]
    assert command(http, env, sid, "SEAL", weight_version=current - 1, seal_ref="S-03").status_code == 409
    assert (
        command(http, env, sid, "SEAL", weight_version=current, seal_ref="S-03").json()["state"]
        == "CLOSING"
    )
    sv.replay(sid, "unload")
    assert read(http, env, sid)["net_g"] == 2100
    assert command(http, env, sid, "REWEIGH", reason="late").status_code == 409
    assert read(http, env, sid)["state"] == "SEALED"
    with connect(env.edge) as c:
        assert c.execute("select count(*) from local_weight where session_id=?", (sid,)).fetchone()[0] == 4
        assert (
            c.execute(
                "select count(*) from local_asset join local_session using(tenant,evidence_id) where session_id=? and local_asset.state=?",
                (sid, "HASHED"),
            ).fetchone()[0]
            == 7
        )


def test_D10_scale_revocation_reweigh(env, http):
    sid = send(http, env, packet(http, env)).json()["session_id"]
    wait(http, env, sid)
    for error in ("drift", "disconnect", "overload"):
        env.supervisor.replay(sid, "standard")
        assert read(http, env, sid)["locked_g"] == 2280
        env.supervisor.replay(sid, error)
        assert read(http, env, sid)["locked_g"] is None
        assert command(http, env, sid, "REWEIGH", reason="manual").is_success
    assert command(http, env, sid, "ABORT", reason="reset").is_success


@pytest.mark.parametrize("fault", ["encoder", "timeout", "side_loss"])
def test_D12_live_loss(env, http, fault):
    sv = env.supervisor
    sv.inject["ST-03"] = fault
    try:
        sid = send(http, env, packet(http, env)).json()["session_id"]
        r = wait(http, env, sid, "QUARANTINED" if fault != "side_loss" else "RECORDING")
        assert r["issues"] or r["gaps"]
        if fault == "side_loss":
            assert command(http, env, sid, "ABORT", reason="defect").is_success
        else:
            assert station(http, env)["state"] == "PAUSED"
    finally:
        sv.inject.clear()
        sv.check("ST-03")


def test_D08_keep_frozen_on_new_boot(env, tmp_path):
    from edge.db import migrate
    from edge.status import StationState
    from edge.supervisor import Supervisor

    path = tmp_path / "retained.db"
    migrate(path)
    with connect(path) as c:
        c.execute(
            "insert into local_session values('DEMO','s','ST-03','e','ticket','old',1,1,'QUARANTINED')"
        )
        c.execute(
            "insert into transfer(tenant,evidence_id,manifest_sha256,state,frozen) values('DEMO','e',?,'HASHED',1)",
            ("a" * 64,),
        )
    sv = Supervisor(StationState(path, key(), env.ticket_key, env.config_hash))
    try:
        assert "RECOVERY_REQUIRED" in sv.check("ST-03")["issues"]
        assert sv.checks["ST-03"]["backlog"] == 1
        with connect(path) as c:
            assert c.execute("select frozen from transfer").fetchone() == (1,)
    finally:
        sv.close()


def test_D09_rc_manual_unreadable_and_scope(env, http):
    ticket = http.post(
        "/v1/shifts", headers=env.headers("receiver", key(), "RC-02"), json=env.shift_body("RC-02")
    ).json()["body"]["shift_ticket_id"]
    device = env.headers("receiver", None, "RC-02")
    st = http.get("/edge/v1/station", headers=device).json()
    local = env.local_headers("RC-02")
    b = dict(
        command_id=key(),
        station_version=st["station_version"],
        shift_ticket_id=ticket,
        source="MANUAL",
        purpose="RETURN",
        local_ticket_id="B99",
        scan_value=None,
        unreadable_reason="label missing",
    )
    h = {**local, "Idempotency-Key": b["command_id"]}
    assert (
        http.post(
            "/edge/v1/scans", headers={**device, "Idempotency-Key": b["command_id"]}, json=b
        ).status_code
        == 401
    )
    assert http.post("/edge/v1/scans", headers=h, json=dict(b, purpose="SHIPMENT")).status_code == 422
    sid = http.post("/edge/v1/scans", headers=h, json=b).json()["session_id"]
    path = "/edge/v1/sessions/" + sid
    assert http.get(path, headers=env.local_headers("ST-03")).status_code == 404
    for _ in range(50):
        cur = http.get(path, headers=local).json()
        if cur["state"] == "RECORDING":
            break
        time.sleep(0.05)
    cmd = dict(
        command_id=key(),
        session_version=cur["session_version"],
        action="ABORT",
        controller_epoch=st["controller_epoch"],
        shift_ticket_id=ticket,
        reason="test",
    )
    assert (
        http.post(
            path + "/commands", headers={**local, "Idempotency-Key": cmd["command_id"]}, json=cmd
        ).status_code
        == 202
    )


def test_D08_no_ticket_replacement_mid_recording(http, env):
    sid = send(http, env, packet(http, env)).json()["session_id"]
    wait(http, env, sid)
    try:
        r = http.post("/v1/shifts", json=env.shift_body(), headers=env.headers("picker", key(), "ST-03"))
        assert r.status_code == 409 and r.json()["code"] == "STATION_BUSY"
    finally:
        command(http, env, sid, "ABORT", reason="done")


def test_D09_offline_registration_during_lookup_outage(http, env):
    b = packet(http, env)
    sv = env.supervisor
    h = {"X-Lab-Key": env.session}
    assert http.post("/lab/device?station=ST-03&action=offline", headers=h).is_success
    try:
        sid = send(http, env, b).json()["session_id"]
        wait(http, env, sid)
        state = http.get("/lab/device?station=ST-03", headers=h).json()
        assert state["offline"] and not (state.get("matched") or {}).get("candidates")
        assert command(http, env, sid, "ABORT", reason="offline").is_success
    finally:
        sv.offline.discard("ST-03")


def test_D11_configurable_measured_tare(http, env):
    sid = send(http, env, packet(http, env)).json()["session_id"]
    wait(http, env, sid)
    try:
        env.supervisor.replay(
            sid, "standard", measurements={"packaging_g": 200, "ice_g": 100, "other_tare_g": 20}
        )
        r = command(
            http,
            env,
            sid,
            "SET_TARE",
            packaging_g=201,
            ice_g=100,
            other_tare_g=20,
            tare_record_id="inconsistent",
        )
        assert r.status_code == 422
        r = command(
            http, env, sid, "SET_TARE", packaging_g=200, ice_g=100, other_tare_g=20, tare_record_id="other"
        )
        assert r.is_success and read(http, env, sid)["net_g"] == 1960
    finally:
        command(http, env, sid, "ABORT", reason="done")


def test_D11_empty_requires_current_operator_confirmation(http, env):
    sid = send(http, env, packet(http, env)).json()["session_id"]
    wait(http, env, sid)
    try:
        amounts = dict(packaging_g=2280, ice_g=0, other_tare_g=0)
        env.supervisor.replay(sid, "standard", measurements=amounts)
        assert command(http, env, sid, "SET_TARE", **amounts, tare_record_id="early").status_code == 422

        def confirm(version):
            return http.post(
                "/lab/device?station=ST-03&action=confirm_empty&sid=" + sid,
                headers={"X-Lab-Key": env.session},
                json={"weight_version": version, **amounts},
            )

        assert confirm(99).status_code == 409
        ref = confirm(1).json()["tare_record_id"]
        assert command(http, env, sid, "SET_TARE", **amounts, tare_record_id="other").status_code == 422
        assert command(http, env, sid, "SET_TARE", **amounts, tare_record_id=ref).is_success
        assert read(http, env, sid)["net_g"] == 0
        assert command(http, env, sid, "SET_TARE", **amounts, tare_record_id="later").status_code == 422
        with connect(env.edge) as c:
            assert (
                c.execute(
                    "select count(*) from event_log where session_id=? and kind='EMPTY_CONFIRMED'", (sid,)
                ).fetchone()[0]
                == 1
            )
    finally:
        command(http, env, sid, "ABORT", reason="done")

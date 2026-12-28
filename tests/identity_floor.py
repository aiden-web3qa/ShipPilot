"""Real cookie gateway, paired HTTP station, generated clips and private receipt verification."""

import json
import time
from contextlib import ExitStack

import httpx
import pytest

from core.common import now, utc
from edge.runtime import load, transaction
from lab.cluster import temporary
from lab.replay import read
from lab.runtime import laboratory
from lab.server import serve
from pilot.identity import protect
from tests.test_service import key

SHIP = "ST-03"
RC = "RC-02"
INITIAL = "temporary-123!"
NEW = "new-pass-9999!"


def post(client, path, body, code=None):
    r = client.post(path, json=body, headers={"Idempotency-Key": body.get("command_id", key())})
    if code is not None:
        assert r.status_code == code, r.text
    else:
        assert r.is_success, r.text
    return r.json()


def get(client, path):
    r = client.get(path)
    assert r.is_success, r.text
    return r.json()


@pytest.fixture(scope="module")
def line(tmp_path_factory):
    root = tmp_path_factory.mktemp("authenticated-floor")
    with temporary() as pg, laboratory(pg, root, pilot=True) as env, ExitStack() as stack:
        store = protect(env, root / "accounts.sqlite3")
        url = stack.enter_context(serve(env.app))

        def browser():
            return stack.enter_context(
                # A second actor can sit idle past the server keep-alive while the first records.
                # Keep the login cookie, but never reuse an idle socket between floor actions.
                httpx.Client(
                    base_url=url,
                    trust_env=False,
                    timeout=60,
                    headers={"X-Workbench": "1", "Connection": "close"},
                )
            )

        admin = browser()
        post(
            admin,
            "/identity/setup",
            dict(code=store.bootstrap, username="rootadmin", display="账号管理员", password=INITIAL),
        )
        crew = {"rootadmin": admin}
        for user, role in [
            ("boss1", "SUPERVISOR"),
            ("desk1", "SERVICE"),
            ("sender1", "PACKER"),
            ("sender2", "PACKER"),
            ("sender3", "PACKER"),
            ("recv1", "RECEIVER"),
            ("recv2", "RECEIVER"),
        ]:
            post(
                admin,
                "/identity/create",
                dict(
                    username=user,
                    display=user,
                    password=INITIAL,
                    roles=[role],
                    reason="工位测试",
                    expires_at=None,
                ),
            )
            h = crew[user] = browser()
            post(h, "/identity/login", dict(username=user, password=INITIAL))
            post(h, "/identity/password", dict(current=INITIAL, password=NEW))
            if role in ("PACKER", "RECEIVER"):
                h.headers["X-Station"] = SHIP if role == "PACKER" else RC
        for i in (0, 7):
            exchange = read("02")["exchanges"][i]
            post(crew["desk1"], exchange["path"], exchange["body"])
        yield env, crew


def issue(h):
    station = h.headers["X-Station"]
    body = get(h, "/lab/state")["shift"][station]
    return post(h, "/v1/shifts", body, 201)["body"]


def status(h):
    return get(h, "/edge/v1/station")


def scan(h, tid, label, value=None, code=202):
    sending = h.headers["X-Station"] == SHIP
    body = dict(
        command_id=key(),
        station_version=status(h)["station_version"],
        shift_ticket_id=tid,
        scan_value=value or ("OUT-0081" if sending else "IN-9016"),
        source="GUN",
        purpose="SHIPMENT" if sending else "RETURN",
        unreadable_reason=None,
        local_ticket_id=label,
    )
    return post(h, "/edge/v1/scans", body, code)


def recording(h, tid, label):
    sid = scan(h, tid, label)["session_id"]
    return wait_recording(h, sid)


def wait_recording(h, sid):
    for _ in range(60):
        current = get(h, "/edge/v1/sessions/" + sid)
        if current["state"] == "RECORDING":
            return sid
        time.sleep(0.05)
    pytest.fail("未进入录像状态")


def command(h, sid, tid, action, **fields):
    path = "/edge/v1/sessions/" + sid
    b = dict(
        command_id=key(),
        shift_ticket_id=tid,
        action=action,
        controller_epoch=status(h)["controller_epoch"],
        session_version=get(h, path)["session_version"],
        **fields,
    )
    return post(h, path + "/commands", b, 202)


@pytest.mark.parametrize(
    ("user", "path"),
    [
        ("sender1", "/lab/device?station=RC-02"),
        ("recv1", "/lab/offline?station=ST-03"),
        ("recv1", "/lab/archive"),
        ("sender1", "/floor/handover?station=ST-03"),
        ("rootadmin", "/floor/handover?station=ST-03"),
        ("boss1", "/lab/archive?station=RC-02"),
        ("desk1", "/edge/v1/station"),
        ("sender1", "/floor/returns"),
    ],
)
def test_identity_station_scope(line, user, path):
    _, crew = line
    assert crew[user].get(path).status_code == 403


@pytest.mark.parametrize(("site", "owner", "peer"), [(SHIP, "sender1", "sender2"), (RC, "recv1", "recv2")])
def test_identity_personal_manifest_and_archive(line, site, owner, peer):
    env, crew = line
    h, other = crew[owner], crew[peer]
    ticket = issue(h)
    assert ticket["actor_id"] == owner
    tid = ticket["shift_ticket_id"]
    sid = recording(h, tid, "CA-" + site)
    device = "/lab/device?station=" + site
    state = get(h, device)
    assert state["ticket"] == tid
    assert state["local"] == state["station_auth"] == {"X-Station": site}
    assert "Bearer " not in str(state) and env.session not in str(state)
    alien = get(other, device)
    assert alien["busy"] and not any(alien[k] for k in ("ticket", "preview", "active", "weights"))
    assert not status(other)["active_session_id"]
    assert not get(other, "/lab/offline?station=" + site)["active_session_id"]
    assert other.get("/edge/v1/sessions/" + sid).status_code == 404
    post(other, device + "&sid=" + sid + "&action=standard", {}, 404)
    post(other, device + "&action=offline", {}, 409)
    post(other, "/v1/shifts", env.shift_body(site), 409)

    def physical(action, **b):
        post(h, device + "&sid=" + sid + "&action=" + action, b)

    if site == RC:
        physical("outside", slot="R-29", hand_off_id="H-29")
    tare = dict(packaging_g=180, ice_g=0 if site == RC else 300, other_tare_g=0)
    physical("standard", **tare)
    if site == RC:
        physical("unpack")
    command(h, sid, tid, "SET_TARE", **tare, tare_record_id=key())
    if site == RC:
        physical("components", goods_g=2100)
    time.sleep(0.25)
    command(h, sid, tid, "SEAL", weight_version=2, seal_ref="SEAL-01")
    assert get(h, "/edge/v1/sessions/" + sid)["state"] == "SEALED"
    archive = "/lab/archive?station=" + site
    item = next(i for i in get(h, archive)["rows"] if i["ticket"] == "CA-" + site)
    eid = item["id"]
    with transaction(env.edge) as c:
        body = json.loads(
            c.execute("select body from sealed_manifest where evidence_id=?", (eid,)).fetchone()[0]
        )
        assert body["operator_id"] == owner and body["shift_ticket_id"] == tid
    assert eid not in str(get(other, archive))
    path = "/lab/archive/" + eid + "?station=" + site
    post(other, path, {}, 404)
    if site == RC:
        # A custody handoff without an assigned case must have an eligible supervisor.
        admin = crew["rootadmin"]

        def toggle(enabled):
            row = next(r for r in post(admin, "/identity/users", {})["items"] if r["username"] == "boss1")
            body = {k: row[k] for k in ("username", "revision", "display", "roles", "expires_at")}
            post(admin, "/identity/update", dict(body, enabled=enabled, reason="收件交接验证"))

        toggle(False)
        assert not get(h, device)["supervisor_ready"]
        assert post(h, path, {}, 409)["code"] == "NO_RESPONSIBLE_STAFF"
        pending = next(i for i in get(h, archive)["rows"] if i["id"] == eid)
        assert not pending["verified"] and pending["digest"] == item["digest"]
        toggle(True)
        post(crew["boss1"], "/identity/login", dict(username="boss1", password=NEW))
        assert get(h, device)["supervisor_ready"]
    post(h, path, {})
    entry = next(i for i in get(h, archive)["rows"] if i["id"] == eid)
    assert entry["verified"] and entry["receipt"]["evidence_id"] == eid
    if site == RC:
        assert other.get("/floor/returns?eid=" + eid).status_code == 404
        assert not get(other, "/floor/returns?rid=R-01")["lots"]
        view = get(h, "/floor/returns?eid=" + eid)
        lot = view["lots"][0]
        receipt = dict(
            local_ticket_id=lot["ticket"],
            evidence_id=eid,
            mapping_version=lot["mapping"],
            hand_off_id="H-29",
            storage_slot="R-29",
            received_at=utc(now()),
            case_version=view["version"],
        )
        post(other, "/v1/returns/R-01/receipts", receipt, 404)
        ack = post(h, "/v1/returns/R-01/receipts", receipt, 201)
        inspect = dict(
            case_version=ack["case_version"],
            evidence_id=eid,
            intake_id=ack["intake_id"],
            weight_version=lot["weight"],
            input_version=1,
            asset_ids=lot["assets"],
            condition_notes=["外观正常"],
            observed_tracking="IN-9016",
            observed_seal=None,
            scope="FULL",
        )
        post(other, "/v1/returns/R-01/inspections", inspect, 404)
        post(h, "/v1/returns/R-01/inspections", inspect, 202)
        assert scan(other, issue(other)["shift_ticket_id"], "CA-" + site, code=409)["code"] == "TICKET_USED"


def test_identity_supervisor_stop_after_disable(line):
    env, crew = line
    name = "sender3"
    admin, h, other, boss = crew["rootadmin"], crew[name], crew["sender2"], crew["boss1"]
    tid = issue(h)["shift_ticket_id"]
    sid = recording(h, tid, "ACTIVE-03")
    path = "/floor/handover"
    before = get(boss, path + "?station=ST-03")
    wait = scan(h, tid, "PENDING-03", "OTHER-0092")
    assert wait["outcome"] == "WAITING"
    assert wait["scan_id"] in status(h)["pending_scan_ids"]
    assert not status(other)["pending_scan_ids"]
    assert not get(other, "/lab/device?station=ST-03")["pending"]
    row = next(x for x in post(admin, "/identity/users", {})["items"] if x["username"] == name)
    post(
        admin,
        "/identity/update",
        dict(
            username=name,
            display=name,
            enabled=False,
            roles=["PACKER"],
            revision=row["revision"],
            expires_at=None,
            reason="停止上岗",
        ),
    )
    assert h.get("/edge/v1/sessions/" + sid).status_code == 401
    assert other.get("/edge/v1/sessions/" + sid).status_code == 404
    info = get(boss, path + "?station=ST-03")
    assert info["active"]["operator"] == name and info["pending"] == 1
    assert "preview" not in info["active"]
    b = dict(station=SHIP, session_id=sid, revision=info["revision"], reason="离岗，实物另行登记")
    post(other, path, b, 403)
    post(boss, path, dict(b, reason=" "), 422)
    post(boss, path, dict(b, revision=before["revision"]), 409)
    post(boss, path, dict(b, session_id=key()), 409)
    result = post(boss, path, b)
    assert result == dict(station=SHIP, state="ABORTED", cancelled=1)
    post(boss, path, b, 409)
    with transaction(env.edge) as c:
        record, meta = load(c, sid)
        assert record["state"] == "ABORTED" and meta["actor"] == name and meta["clips"]
        cancel = c.execute(
            "select state,payload from scan_inbox where scan_id=?", (wait["scan_id"],)
        ).fetchone()
        assert cancel["state"] == "CANCELLED"
        incident = c.execute(
            "select * from incident where id=?", (json.loads(cancel["payload"])["incident"],)
        ).fetchone()
        assert (
            incident["operator"] == "boss1" and json.loads(incident["issues"])[0]["reason"] == b["reason"]
        )
        assert (
            c.execute(
                "select count(*) from event_log where session_id=? and kind='HANDOVER'", (sid,)
            ).fetchone()[0]
            == 1
        )
    assert "ACTIVE-03" not in str(get(other, "/lab/archive?station=ST-03"))
    assert issue(other)["actor_id"] == "sender2"


def test_identity_waiting_owner_and_queue_only_stop(line):
    _, crew = line
    h, other, boss = crew["sender1"], crew["sender2"], crew["boss1"]
    tid = issue(h)["shift_ticket_id"]
    sid = recording(h, tid, "Q-001")
    wait = scan(h, tid, "Q-002", "OTHER-0022")
    command(h, sid, tid, "ABORT", reason="转人工")
    new = issue(other)["shift_ticket_id"]
    assert scan(other, new, "Q-002", "OTHER-0022", 409)["code"] == "TICKET_USED"
    path = "/edge/v1/scans/" + wait["scan_id"] + "/accept"
    post(
        other,
        path,
        dict(
            command_id=key(),
            station_version=status(other)["station_version"],
            shift_ticket_id=new,
            confirmed_ticket="Q-002",
        ),
        404,
    )
    info = get(boss, "/floor/handover?station=ST-03")
    assert info["active"] is None and info["pending"] == 1
    result = post(
        boss,
        "/floor/handover",
        dict(station=SHIP, session_id=None, revision=info["revision"], reason="实物登记后交接"),
    )
    assert result == dict(station=SHIP, state="CLEARED", cancelled=1)
    assert not get(boss, "/floor/handover?station=ST-03")["pending"]


def test_identity_owner_resumes_queued_scan_offline(line):
    env, crew = line
    h = crew["sender1"]
    ticket = issue(h)["shift_ticket_id"]
    first = recording(h, ticket, "Q-011")
    wait = scan(h, ticket, "Q-012", "OTHER-0012")
    command(h, first, ticket, "ABORT", reason="实物转人工")
    path = "/lab/device?station=ST-03"
    post(h, path + "&action=offline", {})
    try:
        offline = get(h, "/lab/offline?station=ST-03")
        assert offline["pending_scan_ids"] == [wait["scan_id"]]
        assert not offline["online"]
        session = post(
            h,
            "/edge/v1/scans/" + wait["scan_id"] + "/accept",
            dict(
                command_id=key(),
                station_version=offline["station_version"],
                shift_ticket_id=ticket,
                confirmed_ticket="Q-012",
            ),
            202,
        )
        second = session["session_id"]
        assert second != first
        wait_recording(h, second)
        with transaction(env.edge) as c:
            _, meta = load(c, second)
            assert meta["actor"] == "sender1" and "_actor" not in meta["scan"]
        assert get(h, "/lab/offline?station=ST-03")["active_session_id"] == second
    finally:
        post(h, path + "&action=online", {})
    command(h, second, ticket, "ABORT", reason="已恢复网络，核对原单")

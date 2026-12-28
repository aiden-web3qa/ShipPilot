"""Live local HTTP authorization checks with private PostgreSQL, SQLite and simulated equipment."""

from contextlib import ExitStack

import httpx
import psycopg
import pytest

from lab.cluster import temporary
from lab.runtime import laboratory
from lab.server import serve
from pilot.identity import protect
from tests.test_service import key, order

OWNER = "Local-owner-pass!"
TEMP = "Created-temporary!"
PASS = "New-account-pass!"
WHY = "本地验收调岗"
MGMT = "/workbench/management/"
HAND = "/workbench/handoffs"
CASES = "/workbench/cases"
ACCOUNT = "/identity/"


def check(response, status=200, code=None):
    assert response.status_code == status, (
        response.request.url.path,
        response.status_code,
        response.text[:350],
    )
    data = response.json()
    if code:
        assert data["code"] == code
    return data


def send(client, path, body, status=200, code=None, idem=None):
    return check(client.post(path, json=body, headers={"Idempotency-Key": idem or key()}), status, code)


def identify(client, action, body=None, status=200, code=None):
    return send(client, ACCOUNT + action, body or {}, status, code)


def new_client(url):
    return httpx.Client(
        base_url=url,
        timeout=45,
        trust_env=False,
        headers={"X-Workbench": "1", "Sec-Fetch-Site": "same-origin", "Origin": url},
    )


def login(client, name, password=PASS):
    data = identify(client, "login", dict(username=name, password=password))
    assert data["username"] == name
    client.headers["X-User"] = name
    return data


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    directory = tmp_path_factory.mktemp("gateway")
    with (
        temporary() as owner,
        laboratory(owner, directory / "lab", pilot=True) as env,
        ExitStack() as stack,
    ):
        accounts = protect(env, directory / "accounts.sqlite3")
        url = stack.enter_context(serve(env.app))
        admin = stack.enter_context(new_client(url))
        assert check(admin.get(ACCOUNT + "status")) == dict(secure=True, setup=True, user=None)
        first = dict(code=accounts.bootstrap, username="owner", password=OWNER, display="安全管理员")
        response = admin.post(ACCOUNT + "setup", json=first)
        assert check(response)["permissions"] == ["accounts"]
        cookie = response.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=strict" in cookie
        assert accounts.bootstrap is None and first["code"] not in response.text
        admin.headers["X-User"] = "owner"
        assert not check(admin.get(ACCOUNT + "status"))["setup"]
        identify(admin, "setup", first, 409, "ALREADY_SETUP")
        yield env, url, admin


def provision(admin, url, name, roles):
    body = dict(username=name, display=name, password=TEMP, roles=roles, reason=WHY, expires_at=None)
    created = identify(admin, "create", body)
    assert created["must_change"]
    client = new_client(url)
    try:
        assert login(client, name, TEMP)["must_change"]
        check(client.get("/lab/state"), 403, "PASSWORD_CHANGE_REQUIRED")
        identify(client, "roles", {}, 403, "PASSWORD_CHANGE_REQUIRED")
        info = identify(client, "password", dict(current=TEMP, password=PASS))
        assert not info["must_change"] and info["username"] == name
        return client
    except BaseException:
        client.close()
        raise


def roster(admin, name):
    return next(r for r in identify(admin, "users")["items"] if r["username"] == name)


def amend(admin, name, **options):
    row = roster(admin, name)
    body = {k: row[k] for k in ("username", "display", "enabled", "expires_at", "roles", "revision")}
    return identify(admin, "update", body | options | {"reason": WHY})


def role(admin, rid, grants, revision=0):
    return identify(
        admin, "role_save", dict(id=rid, display=rid, revision=revision, permissions=grants, reason=WHY)
    )


@pytest.fixture(scope="module")
def team(server):
    env, url, admin = server
    role(admin, "APPROVER", ["approve"])
    role(admin, "MANAGER", ["manage"])
    with ExitStack() as stack:
        staff = {"owner": admin}
        for name, rid in (
            ("manager", "MANAGER"),
            ("relief", "SUPERVISOR"),
            ("support", "SERVICE"),
            ("review", "RISK"),
            ("approver", "APPROVER"),
            ("plead", "APPEAL"),
            ("audit", "AUDITOR"),
            ("health", "OPS"),
        ):
            staff[name] = provision(admin, url, name, [rid])
            stack.callback(staff[name].close)
        yield staff


def test_authenticated_landing_and_principal_are_private(server):
    env, url, admin = server
    with new_client(url) as guest:
        status = guest.get(ACCOUNT + "status")
        assert check(status) == dict(secure=True, setup=False, user=None)
        assert status.headers["cache-control"] == "no-store"
        assert status.headers["x-frame-options"] == "DENY"
        assert check(admin.get(ACCOUNT + "status"))["user"]["username"] == "owner"
        assert check(admin.get("/lab/state"))["shift"] == {}
        assert identify(admin, "me")["permissions"] == ["accounts"]
        for path in (
            "/lab/state",
            CASES,
            MGMT + "state",
            "/appeal/cases",
            "/v1/returns",
            HAND + "?desk=risk",
        ):
            check(guest.get(path), 401, "LOGIN_REQUIRED")
        for op in ("users", "roles", "me", "audit", "logout"):
            identify(guest, op, {}, 401, "LOGIN_REQUIRED")


def test_management_capabilities_split(team):
    assert check(team["manager"].get(MGMT + "state"))["simulated"]
    assert check(team["health"].get(MGMT + "health"))
    assert check(team["audit"].get(MGMT + "audit"))["verified"]
    for path in ("state", "health", "audit"):
        check(team["relief"].get(MGMT + path))
    assert check(team["manager"].get("/lab/state"))["managers"] == ["manager", "relief"]


@pytest.mark.parametrize(
    ("header", "value", "code"),
    [
        ("origin", "https://example.invalid", "LOCAL_ONLY"),
        ("sec-fetch-site", "cross-site", "LOCAL_ONLY"),
        ("host", "localhost", "LOCAL_ONLY"),
        ("authorization", "Bearer mock", "ACCESS_DENIED"),
        ("x-lab-key", "demo", "ACCESS_DENIED"),
        ("x-lab-proof", "demo", "ACCESS_DENIED"),
        ("x-contract-version", "1.1", "ACCESS_DENIED"),
        ("x-internal-key", "untrusted", "ACCESS_DENIED"),
        ("x-user", "manager", "LOGIN_REQUIRED"),
    ],
)
def test_gateway_checks_request_context(server, header, value, code):
    _, _, admin = server
    check(admin.get("/lab/state", headers={header: value}), 401 if code == "LOGIN_REQUIRED" else 403, code)


@pytest.mark.parametrize(
    ("raw", "mime", "status"),
    [
        (b"{}", "text/plain", 415),
        (b"{bad", "application/json", 422),
        (b"[]", "application/json", 422),
        (b'{"x":NaN}', "application/json", 422),
        (b'{"x":1,"x":2}', "application/json", 422),
        (b'{"x":"' + b"x" * 65536 + b'"}', "application/json", 413),
    ],
)
def test_invalid_identity_requests_are_rejected(server, raw, mime, status):
    _, _, admin = server
    check(admin.post(ACCOUNT + "users", content=raw, headers={"content-type": mime}), status, "FIELDS")


def test_method_origin_and_duplicate_parameters(server):
    _, url, admin = server
    check(admin.get(ACCOUNT + "users"), 405, "METHOD")
    check(admin.get(HAND + "?desk=manage&desk=service"), 422, "FIELDS")
    check(admin.post(ACCOUNT + "users", json={}, headers={"x-workbench": "0"}), 403, "LOCAL_ONLY")
    check(admin.get("/lab/state", headers=[("x-user", "owner"), ("x-user", "owner")]), 422, "FIELDS")
    with new_client(url) as other:
        other.cookies.update(admin.cookies)
        check(other.get("/lab/state"), 401, "LOGIN_REQUIRED")
        check(other.post(ACCOUNT + "users", json={}), 401, "LOGIN_REQUIRED")


@pytest.mark.parametrize(
    ("who", "path"),
    [
        ("owner", CASES),
        ("owner", MGMT + "state"),
        ("owner", "/appeal/cases"),
        ("owner", MGMT + "audit"),
        ("support", "/v1/returns"),
        ("support", HAND + "?desk=risk"),
        ("review", HAND + "?desk=service"),
        ("review", "/appeal/cases"),
        ("review", MGMT + "audit"),
        ("review", "/lab/desk"),
        ("manager", MGMT + "audit"),
        ("manager", CASES),
        ("manager", MGMT + "health"),
        ("approver", MGMT + "state"),
        ("approver", "/lab/desk?rid=someone-else"),
        ("health", MGMT + "audit"),
        ("health", MGMT + "state"),
        ("audit", MGMT + "health"),
        ("audit", MGMT + "state"),
        ("audit", CASES),
        ("plead", CASES),
        ("plead", "/lab/state/other"),
        ("relief", "/lab/replay"),
        ("relief", "/lab/secrets"),
        ("relief", "/openapi.json"),
    ],
)
def test_workbench_read_boundaries(team, who, path):
    check(team[who].get(path), 403, "ACCESS_DENIED")


@pytest.mark.parametrize(
    ("who", "path", "action"),
    [
        ("owner", "/v1/orders/events", ""),
        ("support", "/v1/returns/X/reviews", "APPROVE"),
        ("support", "/v1/returns/X/reviews", "INSPECT_FIRST"),
        ("support", "/v1/returns/X/facts", "RECORD"),
        ("support", "/v1/returns/X/view-grants", ""),
        ("review", "/v1/returns", ""),
        ("review", "/v1/returns/X/view-grants", ""),
        ("review", "/v1/returns/X/reviews", "REOPEN"),
        ("review", "/v1/returns/X/reviews", "APPROVE"),
        ("review", "/v1/returns/X/settlements", "CANCEL"),
        ("approver", "/v1/returns/X/facts", "RECORD"),
        ("approver", "/v1/returns/X/reviews", "INSPECT_FIRST"),
        ("approver", "/v1/exports", ""),
        ("approver", "/appeal/actions", "BUILD"),
        ("plead", "/appeal/actions", "APPROVE"),
        ("plead", "/appeal/actions", "REJECT"),
        ("manager", "/appeal/actions", "APPROVE"),
        ("audit", MGMT + "actions", "GATE"),
        ("health", MGMT + "actions", "TEST"),
        ("relief", "/lab/reset", ""),
    ],
)
def test_workbench_mutation_boundaries(team, who, path, action):
    send(team[who], path, dict(action=action), 403, "ACCESS_DENIED")


def test_no_legacy_credentials_in_status_or_landing(server, team):
    env, _, admin = server
    for name, client in team.items():
        data = check(client.get("/lab/state"))
        assert all(not value for value in data["auth"].values())
        assert data["shift"] == {}
        assert bool(data["sample"]) == (name == "support")
        assert env.session not in str(data) and "Bearer " not in str(data)
        assert all("picker" not in n for n in data["reviewers"])
        if client is not admin:
            for op in ("users", "audit", "roles"):
                identify(client, op, {}, 403, "ACCOUNT_DENIED")
    assert {"review", "support"} <= set(check(team["approver"].get("/lab/state"))["reviewers"])


def test_revoke_role_then_disable_and_reactivate(server, team):
    env, url, admin = server
    role(admin, "TEMP_DESK", ["service"])
    with ExitStack() as stack:
        first = provision(admin, url, "cover", ["TEMP_DESK"])
        stack.callback(first.close)
        second = stack.enter_context(new_client(url))
        login(second, "cover")
        assert roster(admin, "cover")["active_sessions"] == 2
        check(first.get(CASES))
        check(second.get(HAND + "?desk=service"))
        role(admin, "TEMP_DESK", ["audit"], 1)
        for old in (first, second):
            assert check(old.get(ACCOUNT + "status"))["user"] is None
            check(old.get(CASES), 401, "LOGIN_REQUIRED")
            identify(old, "me", {}, 401, "LOGIN_REQUIRED")
            send(old, "/v1/orders/events", order("stale"), 401, "LOGIN_REQUIRED")
        assert login(first, "cover")["permissions"] == ["audit"]
        check(first.get(MGMT + "audit"))
        check(first.get(CASES), 403, "ACCESS_DENIED")
        with psycopg.connect(env.owner) as db:
            assert db.execute(
                "select role_code from ship_p1.role_scope where actor_id='cover'"
            ).fetchall() == [("AUDITOR",)]
            assert db.execute(
                "select count(*) from ship_p1.sale_order where order_id='Ostale'"
            ).fetchone() == (0,)
        amend(admin, "cover", enabled=False)
        check(first.get(MGMT + "audit"), 401, "LOGIN_REQUIRED")
        identify(first, "login", dict(username="cover", password=PASS), 401, "INVALID_LOGIN")
        amend(admin, "cover", enabled=True, roles=["OPS"])
        login(first, "cover")
        check(first.get(MGMT + "health"))
        check(first.get(MGMT + "audit"), 403, "ACCESS_DENIED")
        identify(admin, "role_delete", dict(id="TEMP_DESK", revision=2, reason=WHY))
        previous = httpx.Cookies(first.cookies)
        identify(first, "logout")
        first.cookies.update(previous)
        check(first.get(MGMT + "health"), 401, "LOGIN_REQUIRED")
        check(team["support"].get(CASES))
    audit = identify(admin, "audit")["items"]
    assert any(
        row["actor"] == "owner" and row["target"] == "cover" and row["action"] == "update" for row in audit
    )
    assert not any(value in str(audit) for value in (PASS, TEMP, OWNER, env.session))


def test_operations_pause_resume_and_verified_audit(server, team):
    env, _, _ = server
    manager = team["manager"]

    def gate(client):
        return check(client.get(MGMT + "state"))["gate"]

    def switch(client, enabled, revision, idem=None):
        return send(
            client,
            MGMT + "actions",
            dict(action="GATE", enable=enabled, revision=revision, reason=WHY),
            idem=idem,
        )

    before = gate(manager)
    assert before["write_enabled"] and before["shop_id"] == "SHOP-A"
    idem = key()
    try:
        stopped = switch(manager, False, before["revision"], idem)
        assert switch(manager, False, before["revision"], idem) == stopped
        paused = check(manager.get(MGMT + "state"))
        assert env.pilot_paused and not paused["gate"]["workers_enabled"]
        assert all(site["snapshot"]["shop_paused"] for site in paused["sites"].values())
        send(team["support"], "/v1/orders/events", order("blocked"), 503)
        send(
            team["health"],
            MGMT + "actions",
            dict(action="GATE", enable=True, revision=paused["gate"]["revision"], reason=WHY),
            403,
            "ACCESS_DENIED",
        )
    finally:
        if env.pilot_paused:
            switch(team["relief"], True, gate(manager)["revision"])
    restored = gate(manager)
    assert restored["write_enabled"] and restored["workers_enabled"]
    assert not restored["submission_enabled"] and not restored["recycle_enabled"]
    log = check(team["audit"].get(MGMT + "audit"))
    assert log["verified"]
    assert [e["actor"] for e in log["events"] if e["action"] == "PILOT_GATE"][:2] == ["relief", "manager"]
    assert "authorization" not in str(log).lower() and "canonical_body" not in str(log)
    with psycopg.connect(env.owner) as db:
        assert not db.execute("select 1 from ship_p1.sale_order where order_id='Oblocked'").fetchone()


def test_manager_handover_and_reassignment_after_disabling_recipient(server, team):
    _, _, admin = server

    def site():
        return check(team["manager"].get(MGMT + "state"))["sites"]["ST-03"]

    def command(who, action, state, status=200):
        return send(
            team[who],
            "/shift/actions",
            dict(station="ST-03", action=action, revision=state["revision"]),
            status,
        )

    state = site()
    assert state["owner"] == "manager" and not state["handover"]
    command("relief", "HANDOVER", state, 403)
    hand = command("manager", "HANDOVER", state)
    assert hand["handover"]["to"] == "relief" and hand["blocked"]
    command("manager", "ACCEPT", hand, 403)
    progress = command("relief", "ACCEPT", hand)
    assert progress["owner"] == "relief" and not progress["handover"]
    transfer = command("relief", "HANDOVER", progress)
    assert command("manager", "ACCEPT", transfer)["owner"] == "manager"
    command("manager", "HANDOVER", site())
    amend(admin, "relief", enabled=False)
    try:
        check(team["relief"].get(MGMT + "state"), 401, "LOGIN_REQUIRED")
        reassigned = site()
        assert reassigned["owner"] == "manager" and not reassigned["handover"]
        assert reassigned["recent"][0]["action"] == "ACCOUNT_CHANGE"
        assert command("manager", "HANDOVER", reassigned, 409)["code"] == "NO_RELIEF"
    finally:
        amend(admin, "relief", enabled=True)
        login(team["relief"], "relief")


def test_service_to_risk_to_approver_and_scope_filter(server, team):
    env, _, _ = server
    service, risk, approve = team["support"], team["review"], team["approver"]
    sale = order("gateway", tracking="OUT-100001")
    assert send(service, "/v1/orders/events", sale)["status"] == "APPLIED"
    rejected = service.post(
        "/v1/orders/events", json=order("private", "SHOP-B"), headers={"Idempotency-Key": key()}
    )
    assert rejected.status_code in (403, 404)
    refund = dict(
        return_id="R-IDENTITY",
        external_return_no="X-IDENTITY",
        shop_id="SHOP-A",
        platform="DEMO",
        order_id=sale["order_id"],
        kind="RETURN_REFUND",
        event_id=key(),
        occurred_at=sale["occurred_at"],
        deadline_at=None,
        expected_tracking=["IN-PRIVATE-1234"],
        reason_code="SHORT",
        lines=[dict(package_line_id=sale["packages"][0]["lines"][0]["package_line_id"], quantity=1)],
    )
    send(service, "/v1/returns", refund, 201)
    rid = refund["return_id"]
    for c in (service, risk, approve):
        data = check(c.get(CASES))
        assert any(row["return_id"] == rid for row in data["rows"])
        assert "IN-PRIVATE" not in str(data) and "SHOP-B" not in str(data)
    check(risk.get("/v1/returns"))
    old = check(service.get(CASES + "/" + rid))
    assert old["materials"]["expected_tracking_masked"] == ["***1234"]
    item = dict(desk="service", action="SEND", ref=rid, target="risk", revision=old["version"])
    ticket = send(service, HAND, item)
    claim = dict(action="RECEIVE", id=ticket["id"], desk="risk")
    send(service, HAND, claim, 403, "ACCESS_DENIED")
    accepted = send(risk, HAND, claim)
    assert accepted["state"] == "RECEIVED"
    history = check(risk.get(HAND + "?desk=risk&box=history"))
    entry = next(t for t in history["items"] if t["id"] == ticket["id"])
    assert entry["actor"] == "support" and entry["receiver"] == "review"
    request = dict(
        action="REQUEST_INFO",
        case_version=old["version"],
        reason="补充称量明细",
        evidence_ids=[],
        eval_id=(old["latest_eval"] or {}).get("eval_id"),
    )
    path = "/v1/returns/" + rid + "/reviews"
    send(approve, path, request, 403, "ACCESS_DENIED")
    send(risk, path, request)
    send(service, path, request, 409)
    state = check(approve.get(CASES + "/" + rid))
    assert state["status"] == "NEED_INFO" and state["version"] == old["version"] + 1
    assert state["actions"][0]["reason"] == request["reason"]
    send(service, path, request | {"case_version": state["version"], "action": "CANCEL"})
    assert check(risk.get(CASES + "/" + rid))["status"] == "CANCELLED"
    with psycopg.connect(env.owner) as db:
        assert not db.execute("select 1 from ship_p1.sale_order where order_id='Oprivate'").fetchone()


def test_appeal_requires_distinct_permissions_and_real_review(team):
    from pilot.appeal import DEFAULT

    author = team["plead"]
    approver = team["approver"]
    cid = "DEMO-FULL"

    def state(client):
        return check(client.get("/appeal/state", params={"case_id": cid}))

    def action(client, stage, action, **params):
        return send(
            client,
            "/appeal/actions",
            dict(case_id=cid, revision=stage["revision"], action=action, **params),
        )

    for client in (author, approver):
        assert cid in [r["id"] for r in check(client.get("/appeal/cases"))["cases"]]
    draft = action(author, state(author), "BUILD", platform="SIM", **DEFAULT)
    assert not draft["issues"] and draft["simulated"] and not draft["production_open"]
    pending = action(author, draft, "REQUEST")
    assert pending["status"] == "PENDING"
    review = dict(
        case_id=cid, action="APPROVE", revision=pending["revision"], reviewed_sha256=pending["zip_sha256"]
    )
    send(author, "/appeal/actions", review, 403, "ACCESS_DENIED")
    assert state(approver)["status"] == "PENDING"
    approved = send(approver, "/appeal/actions", review)
    assert approved["status"] == "APPROVED" and approved["approver"] == "approver"
    request = dict(case_id=cid, revision=approved["revision"], name="submission.zip")
    send(approver, "/appeal/grant", request, 403, "ACCESS_DENIED")
    grant = send(author, "/appeal/grant", request)
    url = "/appeal/download/" + grant["token"]
    check(approver.get(url), 403, "ACCESS_DENIED")
    zip_bytes = author.get(url, headers={"Range": "bytes=0-31"})
    assert (
        zip_bytes.status_code == 206
        and zip_bytes.content.startswith(b"PK")
        and len(zip_bytes.content) == 32
    )


def test_requester_with_two_roles_still_cannot_self_approve(server, team):
    from pilot.appeal import DEFAULT

    _, url, admin = server
    client = provision(admin, url, "hybrid", ["APPEAL", "APPROVER"])
    try:
        case = "DEMO-REFUND"
        state = check(client.get("/appeal/state", params={"case_id": case}))
        path = "/appeal/actions"
        draft = send(
            client,
            path,
            dict(action="BUILD", case_id=case, revision=state["revision"], platform="SIM", **DEFAULT),
        )
        pending = send(client, path, dict(action="REQUEST", case_id=case, revision=draft["revision"]))
        grant = dict(
            action="APPROVE",
            case_id=case,
            revision=pending["revision"],
            reviewed_sha256=pending["zip_sha256"],
        )
        send(client, path, grant, 403, "INDEPENDENT_APPROVAL")
        send(team["approver"], path, grant | {"reviewed_sha256": "0" * 64}, 409, "REVIEW_REQUIRED")
        approved = send(team["approver"], path, grant)
        assert approved["approver"] == "approver" and approved["requester"] == "hybrid"
    finally:
        client.close()


def test_password_reset_and_manual_session_revocation(server):
    _, url, admin = server
    name = "duty"
    client = provision(admin, url, name, ["AUDITOR"])
    try:
        before = roster(admin, name)
        command = dict(username=name, revision=before["revision"], reason=WHY)
        identify(admin, "revoke", command)
        check(client.get(MGMT + "audit"), 401, "LOGIN_REQUIRED")
        identify(admin, "reset", command | {"password": TEMP}, 409, "STALE_REVISION")
        login(client, name)
        check(client.get(MGMT + "audit"))
        identify(admin, "reset", command | {"password": TEMP, "revision": roster(admin, name)["revision"]})
        check(client.get(MGMT + "audit"), 401, "LOGIN_REQUIRED")
        identify(client, "login", dict(username=name, password=PASS), 401, "INVALID_LOGIN")
        assert login(client, name, TEMP)["must_change"]
        check(client.get(MGMT + "audit"), 403, "PASSWORD_CHANGE_REQUIRED")
        fresh = "New-Shift-Password!"
        identify(client, "password", dict(current=TEMP, password=fresh))
        assert check(client.get(MGMT + "audit"))["verified"]
    finally:
        client.close()


def test_originals_permission_requires_visible_case_and_is_revocable(server, team):
    _, url, admin = server
    name = "evidence"
    client = provision(admin, url, name, ["RISK", "ORIGINALS"])
    try:
        path = "/v1/returns/R-MISSING/view-grants"
        request = dict(
            case_version=1, evidence_id=key(), asset_id=key(), asset_version=key(), purpose="REVIEW"
        )
        send(team["review"], path, request, 403, "ACCESS_DENIED")
        send(client, path, request, 404)
        amend(admin, name, roles=["RISK"])
        send(client, path, request, 401, "LOGIN_REQUIRED")
        login(client, name)
        check(client.get(CASES))
        send(client, path, request, 403, "ACCESS_DENIED")
    finally:
        client.close()

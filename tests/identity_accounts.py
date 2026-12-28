"""Offline acceptance for the private account store. No lab, hardware or PG required."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta

import pytest

from core.common import Problem, now, utc
from pilot import account_roles, accounts
from pilot.accounts import Accounts

ROOT = "Plant-Owner-Credential!"
TEMP = "Temporary-Credential!"
PASS = "Employee-Credential!"
REASON = "夜班调岗"
NEW = dict(
    username="alice", display="小陈", roles=["PACKER"], password=TEMP, reason=REASON, expires_at=None
)
ROLE = dict(id="NIGHT", display="夜班", revision=0, permissions=["risk"], reason=REASON)


def init(store):
    return dict(code=store.bootstrap, username="owner", display="安全管理员", password=ROOT)


@pytest.fixture
def manager(tmp_path):
    store = Accounts(tmp_path / "db.sqlite3")
    _, admin = store.dispatch("setup", init(store))
    assert admin
    return store, admin


def denied(code, fn, *args):
    with pytest.raises(Problem) as exc:
        fn(*args)
    assert exc.value.code == code


def sign_in(store, name, password):
    data, session = store.dispatch("login", dict(username=name, password=password))
    assert session and store.principal(session) == data
    return session


def activate(store, admin, **options):
    body = NEW | options
    store.dispatch("create", body, admin)
    first = sign_in(store, body["username"], body["password"])
    _, session = store.dispatch("password", dict(current=body["password"], password=PASS), first)
    assert session
    return session


def action(row):
    return dict(username=row["username"], revision=row["revision"], reason=REASON)


def update(row, **options):
    return action(row) | {k: row[k] for k in ("display", "roles", "enabled", "expires_at")} | options


def test_setup_once_scope_and_restart(tmp_path):
    store = Accounts(tmp_path / "private" / "db.sqlite3")
    initial = init(store)
    assert store.requires_setup() and len(initial["code"]) >= 32
    denied("INVALID_BOOTSTRAP", store.dispatch, "setup", initial | {"code": ""})
    denied("INVALID_BOOTSTRAP", store.dispatch, "setup", initial | {"code": "错误的凭据"})
    denied("FIELDS", store.dispatch, "setup", initial | {"roles": ["PACKER"]})
    assert store.requires_setup()
    actor, token = store.dispatch("setup", initial)
    assert token and actor["permissions"] == ["accounts"] and actor["roles"] == ["ADMIN"]
    assert [actor[k] for k in ("tenant", "shop", "warehouse")] == ["DEMO", "SHOP-A", "WH1"]
    assert not actor["must_change"] and not store.requires_setup() and store.bootstrap is None
    denied("ALREADY_SETUP", store.dispatch, "setup", initial)
    assert initial["code"].encode() not in store.path.read_bytes()
    reopened = Accounts(store.path)
    assert reopened.bootstrap is None and not reopened.requires_setup()
    denied("LOGIN_REQUIRED", reopened.principal, token)
    sign_in(reopened, "OWNER", ROOT)


def test_racing_bootstrap_creates_one_admin(tmp_path):
    store = Accounts(tmp_path / "db.sqlite3")
    initial = init(store)

    def attempt(user):
        try:
            return store.dispatch("setup", initial | {"username": user})[0]["roles"][0]
        except Problem as exc:
            return exc.code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(attempt, ["owner1", "owner2"])) == ["ADMIN", "ALREADY_SETUP"]
    assert len(store.directory()) == 1


@pytest.mark.parametrize(
    ("override", "error"),
    [
        ({"username": "a!"}, "USERNAME"),
        ({"username": "PICKER"}, "RESERVED_USERNAME"),
        ({"username": "OWNER"}, "USER_EXISTS"),
        ({"roles": ["NO_SUCH"]}, "ROLE_NOT_FOUND"),
        ({"roles": ["ADMIN", "PACKER"]}, "ADMIN_EXCLUSIVE"),
        ({"roles": ["ORIGINALS", "PACKER"]}, "ORIGINALS_REQUIRE_REVIEW"),
        ({"roles": []}, "ROLE_REQUIRED"),
        ({"roles": ["OPS", "OPS"]}, "ROLE_REQUIRED"),
        ({"roles": [{}]}, "ROLE_REQUIRED"),
        ({"display": "    "}, "DISPLAY"),
        ({"reason": "\t"}, "REASON"),
        ({"permissions": ["accounts"]}, "FIELDS"),
        ({"tenant": "OTHER"}, "FIELDS"),
        ({"expires_at": "2021-01-01T00:00:00Z"}, "EXPIRY"),
        ({"expires_at": "2099-01-01T00:00:00"}, "EXPIRY"),
        ({"roles": ["ADMIN"], "expires_at": "2099-01-01T00:00:00Z"}, "EXPIRY"),
        ({"password": "short"}, "PASSWORD_POLICY"),
        ({"password": "x" * 12}, "PASSWORD_POLICY"),
        ({"password": "Xf" * 65}, "PASSWORD_POLICY"),
        ({"username": "long_username", "password": "long_username"}, "PASSWORD_POLICY"),
        ({"password": TEMP, "reason": "临时密钥" + TEMP}, "FIELDS"),
    ],
)
def test_invalid_account_inputs_are_atomic(manager, override, error):
    store, admin = manager
    denied(error, store.dispatch, "create", NEW | override, admin)
    assert len(store.directory()) == 1


def test_temp_credentials_and_role_access(manager):
    store, admin = manager
    store.dispatch("create", NEW, admin)
    first = sign_in(store, "alice", TEMP)
    second = sign_in(store, "ALICE", TEMP)
    assert store.dispatch("me", {}, first)[0]["must_change"]
    denied("PASSWORD_CHANGE_REQUIRED", store.dispatch, "users", {}, first)
    denied("CURRENT_PASSWORD", store.dispatch, "password", dict(current="incorrect", password=PASS), first)
    denied("PASSWORD_REUSED", store.dispatch, "password", dict(current=TEMP, password=TEMP), first)
    actor, fresh = store.dispatch("password", dict(current=TEMP, password=PASS), first)
    assert fresh and not actor["must_change"] and actor["permissions"] == ["shipping"]
    for old in (first, second):
        denied("LOGIN_REQUIRED", store.principal, old)
    denied("INVALID_LOGIN", store.dispatch, "login", dict(username="alice", password=TEMP))
    for op in (
        "users",
        "roles",
        "audit",
        "update",
        "unlock",
        "revoke",
        "reset",
        "create",
        "role_save",
        "role_delete",
    ):
        denied("ACCOUNT_DENIED", store.dispatch, op, {}, fresh)
    assert store.dispatch("logout", {}, fresh) == ({"ok": True}, None)
    denied("LOGIN_REQUIRED", store.principal, fresh)
    denied("LOGIN_REQUIRED", store.dispatch, "users", {})
    denied("LOGIN_REQUIRED", store.principal, "伪造身份")
    assert store.principal(admin)["username"] == "owner"


def test_account_disabled_revoked_and_reset(manager):
    store, admin = manager
    token = activate(store, admin)
    sign_in(store, "alice", PASS)
    alice, _ = store.dispatch("users", {}, admin)[0]["items"]
    assert alice["active_sessions"] == 2 and alice["last_login"]
    revoked, _ = store.dispatch("revoke", action(alice), admin)
    assert revoked["active_sessions"] == 0
    denied("LOGIN_REQUIRED", store.principal, token)
    token = sign_in(store, "alice", PASS)
    denied("STALE_REVISION", store.dispatch, "update", update(alice, enabled=False), admin)
    disabled, _ = store.dispatch("update", update(revoked, enabled=False), admin)
    denied("LOGIN_REQUIRED", store.principal, token)
    denied("INVALID_LOGIN", store.dispatch, "login", dict(username="alice", password=PASS))
    enabled, _ = store.dispatch("update", update(disabled, enabled=True, roles=["RECEIVER"]), admin)
    old = sign_in(store, "alice", PASS)
    assert store.principal(old)["permissions"] == ["returns"]
    denied("PASSWORD_REUSED", store.dispatch, "reset", action(enabled) | {"password": PASS}, admin)
    reset, _ = store.dispatch("reset", action(enabled) | {"password": TEMP}, admin)
    assert reset["must_change"] and reset["active_sessions"] == 0
    denied("LOGIN_REQUIRED", store.principal, old)
    denied("INVALID_LOGIN", store.dispatch, "login", dict(username="alice", password=PASS))
    assert store.principal(sign_in(store, "alice", TEMP))["must_change"]


def test_lockout_revokes_sessions_and_admin_unlock(manager):
    store, admin = manager
    token = activate(store, admin)
    for i in range(6):
        denied(
            "INVALID_LOGIN" if i < 4 else "ACCOUNT_LOCKED",
            store.dispatch,
            "login",
            dict(username="alice", password="wrong"),
        )
    denied("LOGIN_REQUIRED", store.principal, token)
    denied("ACCOUNT_LOCKED", store.dispatch, "login", dict(username="alice", password=PASS))
    user = store.directory()[0]
    assert user["locked_until"] and user["active_sessions"] == 0
    changed, _ = store.dispatch("unlock", action(user), admin)
    assert changed["locked_until"] is None
    sign_in(store, "alice", PASS)
    events = store.dispatch("audit", {}, admin)[0]["items"]
    assert len([x for x in events if x["action"] == "locked"]) == 1
    assert len([x for x in events if x["action"] == "login_failed"]) == 7


def test_automatic_unlock_and_failed_password_change(manager, monkeypatch):
    store, admin = manager
    stamp = now()
    monkeypatch.setattr(accounts, "now", lambda: stamp)
    for i in range(5):
        denied(
            "CURRENT_PASSWORD" if i < 4 else "ACCOUNT_LOCKED",
            store.dispatch,
            "password",
            dict(current="incorrect", password=PASS),
            admin,
        )
    denied("LOGIN_REQUIRED", store.principal, admin)
    stamp += timedelta(minutes=15)
    sign_in(store, "owner", ROOT)


def test_absolute_and_idle_timeouts(manager, monkeypatch):
    store, admin = manager
    stamp = now()
    monkeypatch.setattr(accounts, "now", lambda: stamp)
    idle = sign_in(store, "owner", ROOT)
    stamp += timedelta(minutes=20)
    assert store.principal(admin)["username"] == "owner"
    stamp += timedelta(minutes=10)
    denied("LOGIN_REQUIRED", store.principal, idle)
    for _ in range(22):
        assert store.principal(admin)["username"] == "owner"
        stamp += timedelta(minutes=20)
    assert store.principal(admin)["username"] == "owner"
    stamp += timedelta(minutes=10)
    denied("LOGIN_REQUIRED", store.principal, admin)
    assert store.directory()[0]["active_sessions"] == 0


def test_account_expiry_caps_session_and_denies_login(manager, monkeypatch):
    store, admin = manager
    stamp = now()
    for module in (accounts, account_roles):
        monkeypatch.setattr(module, "now", lambda: stamp)
    until = utc(stamp + timedelta(minutes=10))
    token = activate(store, admin, expires_at=until)
    actor = store.principal(token)
    assert actor["account_expires_at"] == actor["expires_at"] == until
    stamp += timedelta(minutes=10)
    denied("LOGIN_REQUIRED", store.principal, token)
    denied("INVALID_LOGIN", store.dispatch, "login", dict(username="alice", password=PASS))
    assert store.directory()[0]["active_sessions"] == 0
    expired, _ = store.dispatch("update", update(store.directory()[0], enabled=False), admin)
    assert expired["expires_at"] == until and not expired["enabled"]


def test_last_admin_self_change_and_replacement(manager):
    store, admin = manager
    owner = store.directory()[0]
    denied("LAST_ADMIN", store.dispatch, "update", update(owner, roles=["OPS"]), admin)
    denied("LAST_ADMIN", store.dispatch, "update", update(owner, enabled=False), admin)
    denied("SELF_CHANGE", store.dispatch, "reset", action(owner) | {"password": TEMP}, admin)
    denied("SELF_CHANGE", store.dispatch, "revoke", action(owner), admin)
    backup = activate(store, admin, roles=["ADMIN"])
    denied("SELF_CHANGE", store.dispatch, "update", update(owner, roles=["OPS"]), admin)
    disabled, _ = store.dispatch("update", update(owner, enabled=False), backup)
    denied("LOGIN_REQUIRED", store.principal, admin)
    assert not disabled["enabled"]
    denied("LAST_ADMIN", store.dispatch, "update", update(store.directory()[0], enabled=False), backup)


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"id": "ADMIN"}, "BUILTIN_ROLE"),
        ({"id": "demo"}, "ROLE_ID"),
        ({"permissions": []}, "PERMISSION_REQUIRED"),
        ({"permissions": ["risk", "risk"]}, "PERMISSION_REQUIRED"),
        ({"permissions": ["admin"]}, "INVALID_PERMISSION"),
        ({"permissions": ["accounts"]}, "ADMIN_PERMISSION_RESERVED"),
        ({"revision": True}, "FIELDS"),
        ({"revision": False}, "FIELDS"),
        ({"revision": 7}, "ROLE_NOT_FOUND"),
    ],
)
def test_role_mutation_validation(manager, changes, error):
    store, admin = manager
    denied(error, store.dispatch, "role_save", ROLE | changes, admin)
    result, _ = store.dispatch("roles", {}, admin)
    assert all(r["builtin"] for r in result["items"])
    assert result["permissions"] == account_roles.PERMISSIONS


def test_role_lifecycle_and_persistence(manager):
    store, admin = manager
    created, _ = store.dispatch("role_save", ROLE, admin)
    assert not created["builtin"] and created["assigned"] == 0
    denied("ROLE_EXISTS", store.dispatch, "role_save", ROLE, admin)
    reopened = Accounts(store.path)
    new = sign_in(reopened, "owner", ROOT)
    catalogue, _ = reopened.dispatch("roles", {}, new)
    assert created in catalogue["items"]
    removed = dict(id="NIGHT", revision=1, reason=REASON)
    denied("BUILTIN_ROLE", reopened.dispatch, "role_delete", removed | {"id": "ADMIN"}, new)
    denied("STALE_REVISION", reopened.dispatch, "role_delete", removed | {"revision": 3}, new)
    assert reopened.dispatch("role_delete", removed, new)[0] == {"ok": True}
    denied("ROLE_NOT_FOUND", reopened.dispatch, "role_delete", removed, new)
    replacement, _ = reopened.dispatch("role_save", ROLE, new)
    assert replacement["revision"] > created["revision"]
    denied("STALE_REVISION", reopened.dispatch, "role_delete", removed, new)


def test_custom_role_change_revokes_only_affected_members_atomically(manager):
    store, admin = manager
    store.dispatch("role_save", ROLE, admin)
    first = activate(store, admin, roles=["NIGHT"])
    second = activate(store, admin, username="bravo", roles=["NIGHT", "ORIGINALS"])
    assert store.principal(second)["permissions"] == ["originals", "risk"]
    denied("ROLE_IN_USE", store.dispatch, "role_delete", dict(id="NIGHT", revision=1, reason=REASON), admin)
    revision = ROLE | {"permissions": ["ops"], "revision": 1}
    denied("ORIGINALS_REQUIRE_REVIEW", store.dispatch, "role_save", revision, admin)
    assert store.principal(first)["permissions"] == ["risk"]
    assert store.principal(second)["permissions"] == ["originals", "risk"]
    before = store.directory()
    saved, _ = store.dispatch("role_save", revision | {"permissions": ["service"]}, admin)
    assert saved["assigned"] == 2 and saved["revision"] == 2
    for token in (first, second):
        denied("LOGIN_REQUIRED", store.principal, token)
    assert store.principal(admin)["permissions"] == ["accounts"]
    after = store.directory()
    assert [r["revision"] for r in after] == [r["revision"] + int(r["username"] != "owner") for r in before]
    assert after[0]["permissions"] == ["service"] and after[1]["permissions"] == ["originals", "service"]
    denied("STALE_REVISION", store.dispatch, "role_save", revision, admin)
    denied("STALE_REVISION", store.dispatch, "update", update(before[0], roles=["OPS"]), admin)
    assert store.principal(sign_in(store, "bravo", PASS))["permissions"] == ["originals", "service"]


def test_parallel_saves_do_not_silently_overwrite(manager):
    store, admin = manager

    def save(payload):
        try:
            return store.dispatch("role_save", payload, admin)[0]["revision"]
        except Problem as exc:
            return exc.code

    with ThreadPoolExecutor(2) as pool:
        assert set(pool.map(save, [ROLE, ROLE])) == {1, "ROLE_EXISTS"}
        changes = [ROLE | {"revision": 1, "permissions": [p]} for p in ("audit", "shipping")]
        assert set(pool.map(save, changes)) == {2, "STALE_REVISION"}


def test_authentication_material_is_not_exposed(manager):
    store, admin = manager
    token = activate(store, admin)
    denied(
        "INVALID_LOGIN", store.dispatch, "login", dict(username="missing", password="wrong-password-1234")
    )
    exposed = json.dumps([store.dispatch(op, {}, admin)[0] for op in ("users", "roles", "audit", "me")])
    for secret in (ROOT, PASS, TEMP, admin, token, "wrong-password-1234"):
        assert secret not in exposed and secret.encode() not in store.path.read_bytes()
    for column in ("verifier", "salt", "handle"):
        assert column not in exposed
    with closing(sqlite3.connect(store.path)) as db:
        salts = db.execute("select salt,verifier from accounts").fetchall()
        assert len({s for s, _ in salts}) == 2
        assert all(len(s) == 16 and len(v) == 32 for s, v in salts)
    events = store.dispatch("audit", {}, admin)[0]["items"]
    assert events[0]["action"] == "login_failed" and events[0]["actor"] == "-"
    assert any(e["actor"] == "owner" and e["target"] == "alice" and e["reason"] == REASON for e in events)


def test_background_polls_cannot_extend_idle_lifetime(manager, monkeypatch):
    store, admin = manager
    stamp = now()
    monkeypatch.setattr(accounts, "now", lambda: stamp)
    for _ in range(5):
        stamp += timedelta(minutes=5)
        assert store.principal(admin, touch=False)["username"] == "owner"
        assert store.dispatch("me", {}, admin)[0]["username"] == "owner"
    stamp += timedelta(minutes=5)
    denied("LOGIN_REQUIRED", store.principal, admin)
    denied("LOGIN_REQUIRED", store.dispatch, "me", {}, admin)


def test_concurrent_creation_and_edits_are_serialized(manager):
    store, admin = manager

    def send(op, payload):
        try:
            return store.dispatch(op, payload, admin)[0]["revision"]
        except Problem as exc:
            return exc.code

    with ThreadPoolExecutor(2) as pool:
        same_name = [NEW, NEW | {"username": "ALICE"}]
        assert set(pool.map(send, ["create"] * 2, same_name)) == {1, "USER_EXISTS"}
        alice = store.directory()[0]
        changes = [update(alice, roles=[role]) for role in ("RISK", "SERVICE")]
        assert set(pool.map(send, ["update"] * 2, changes)) == {2, "STALE_REVISION"}
    assert len(store.directory()) == 2
    assert store.directory()[0]["roles"] in (["RISK"], ["SERVICE"])

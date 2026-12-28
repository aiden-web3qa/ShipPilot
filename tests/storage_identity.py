"""Account migration and restore boundaries. Every path here is local to a disposable test."""

import shutil
import sqlite3
from contextlib import closing
from uuid import uuid4

import pytest

from core.common import Problem
from pilot import persist_identity as identity
from pilot.accounts import Accounts
from pilot.persist_archive import snapshot
from tests.identity_accounts import ROLE, ROOT, activate, init, sign_in

INSTALL = uuid4().hex


def rows(path, query):
    with closing(sqlite3.connect(path)) as db:
        return db.execute(query).fetchall()


def execute(path, script):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(script)


def rejected(fn, *args, **kwargs):
    with pytest.raises(Problem) as e:
        fn(*args, **kwargs)
    assert (e.value.status, e.value.code) == (409, "ACCOUNT_STORE")


def owner_file(folder):
    store = Accounts(folder / "账号 数据.sqlite3")
    _, admin = store.dispatch("setup", init(store))
    assert admin
    return store, admin


def test_storage_identity_original_admin_audit_custom_role_snapshot(tmp_path):
    store, admin = owner_file(tmp_path)
    store.dispatch("role_save", ROLE, admin)
    user = activate(store, admin, roles=[ROLE["id"]])
    assert store.principal(user)["permissions"] == ["risk"]
    path = store.path
    before = rows(path, "select * from audit order by id")
    members = rows(path, "select * from accounts order by username")
    identity.check(path)
    assert rows(path, "pragma user_version") == [(0,)]
    rejected(identity.check, path, INSTALL)
    rejected(identity.migrate, path, INSTALL, allow_legacy=False)
    identity.migrate(path, INSTALL, allow_legacy=True)
    assert rows(path, "pragma user_version") == [(1,)]
    metadata = rows(path, "select * from storage_format")
    assert len(metadata) == 1 and metadata[0][:3] == (1, INSTALL, 1)
    identity.migrate(path, INSTALL, allow_legacy=False)
    identity.check(path, INSTALL)
    assert rows(path, "select * from storage_format") == metadata
    assert rows(path, "select * from audit order by id") == before
    assert rows(path, "select * from accounts order by username") == members
    dest = tmp_path / "恢复" / "accounts.sqlite3"
    snapshot(path, dest, accounts=True)
    identity.check(dest, INSTALL)
    assert rows(dest, "select * from storage_format") == metadata
    assert rows(dest, "select * from sessions") == []
    assert rows(dest, "select * from audit order by id") == before
    assert store.principal(admin)["roles"] == ["ADMIN"]
    copy = Accounts(dest)
    assert not copy.bootstrap
    with pytest.raises(Problem, match="LOGIN_REQUIRED"):
        copy.principal(admin)
    renewed = sign_in(copy, "owner", ROOT)
    assert copy.principal(renewed)["roles"] == ["ADMIN"]
    accounts = copy.directory()
    assert next(a["permissions"] for a in accounts if a["username"] == "alice") == ["risk"]
    assert len(rows(dest, "select id from audit")) == len(before) + 1
    identity.check(dest, INSTALL)


def test_storage_identity_fresh_setup_can_finish_after_restart(tmp_path):
    path = tmp_path / "account.sqlite3"
    original = Accounts(path)
    assert original.bootstrap
    identity.migrate(path, INSTALL, allow_legacy=True)
    identity.check(path, INSTALL)
    reopened = Accounts(path)
    assert reopened.bootstrap and reopened.bootstrap != original.bootstrap
    reopened.dispatch("setup", init(reopened))
    identity.check(path, INSTALL)


def test_storage_identity_other_install_cannot_adopt_or_open(tmp_path):
    store, token = owner_file(tmp_path)
    identity.migrate(store.path, INSTALL, allow_legacy=True)
    other = uuid4().hex
    before = store.path.read_bytes()
    rejected(identity.check, store.path, other)
    rejected(identity.migrate, store.path, other, allow_legacy=True)
    rejected(identity.migrate, store.path, other, allow_legacy=False)
    assert store.path.read_bytes() == before
    assert store.principal(token)["roles"] == ["ADMIN"]


def test_storage_identity_fault_after_format_and_version_rolls_back(tmp_path, monkeypatch):
    store, token = owner_file(tmp_path)
    old = identity._validate
    marks = []

    def interrupt(db, install, legacy):
        version = old(db, install, legacy)
        marks.append(version)
        if version:
            raise sqlite3.OperationalError("simulated disk error")
        return version

    with monkeypatch.context() as patched:
        patched.setattr(identity, "_validate", interrupt)
        rejected(identity.migrate, store.path, INSTALL, allow_legacy=True)
    assert marks == [0, 1]
    assert rows(store.path, "pragma user_version") == [(0,)]
    assert not rows(store.path, "select name from sqlite_schema where name='storage_format'")
    assert store.principal(token)["roles"] == ["ADMIN"]
    identity.migrate(store.path, INSTALL, allow_legacy=True)
    identity.check(store.path, INSTALL)


@pytest.mark.parametrize("content", [None, b"", b"not a database"], ids=["missing", "blank", "invalid"])
def test_storage_identity_does_not_create_or_replace_bad_path(tmp_path, content):
    path = tmp_path / "missing" / "accounts.sqlite3"
    if content is not None:
        path.parent.mkdir()
        path.write_bytes(content)
    rejected(identity.check, path)
    rejected(identity.migrate, path, INSTALL, allow_legacy=True)
    if content is None:
        assert not path.parent.exists()
    else:
        assert path.read_bytes() == content


@pytest.fixture(scope="module")
def prior(tmp_path_factory):
    return owner_file(tmp_path_factory.mktemp("legacy"))[0].path


@pytest.mark.parametrize(
    "mutation",
    [
        "drop index sessions_user",
        "create trigger unexpected before insert on accounts begin select 1; end;",
        "alter table accounts add column extra text",
        "drop table audit",
        "pragma user_version=2",
        "insert into membership values ('missing','ADMIN')",
        "update roles set permissions='[]' where id='ADMIN'",
        "delete from roles where id='PACKER'",
        "update accounts set salt=x'00'",
        "update accounts set enabled=0",
        "delete from membership",
        "delete from audit",
        "delete from membership; delete from sessions; delete from accounts",
    ],
    ids=[
        "index",
        "trigger",
        "extra-column",
        "audit-table",
        "future",
        "orphan",
        "admin-permissions",
        "missing-builtin",
        "broken-verifier",
        "no-admin",
        "no-role",
        "no-setup-log",
        "bootstrap-reopened",
    ],
)
def test_storage_identity_partial_legacy_store_rejected(tmp_path, prior, mutation):
    path = tmp_path / "local.sqlite3"
    shutil.copyfile(prior, path)
    execute(path, mutation)
    before = path.read_bytes()
    rejected(identity.check, path)
    rejected(identity.migrate, path, INSTALL, allow_legacy=True)
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "mutation",
    [
        "drop table storage_format",
        "delete from storage_format",
        "pragma user_version=0",
        "update storage_format set install=''",
        "pragma user_version=2",
    ],
    ids=["missing-format", "no-binding", "downgrade", "blank-install", "future"],
)
def test_storage_identity_binding_drift_cannot_be_repaired_by_rebinding(tmp_path, prior, mutation):
    path = tmp_path / "local.sqlite3"
    shutil.copyfile(prior, path)
    identity.migrate(path, INSTALL, allow_legacy=True)
    execute(path, mutation)
    rejected(identity.check, path, INSTALL)
    rejected(identity.migrate, path, INSTALL, allow_legacy=True)

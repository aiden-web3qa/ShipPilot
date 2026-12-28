"""Recognize and bind the existing independent account store before a persistent pilot opens it."""

import re
import sqlite3
from contextlib import closing
from pathlib import Path

from core.common import Problem, now, require, utc
from pilot import account_roles as roles
from pilot.accounts import _SCHEMA

VERSION = 1
_FORMAT = """create table storage_format(
    singleton integer primary key check(singleton=1),
    install text not null,version integer not null check(version=1),adopted_at text not null)"""


def _expect(valid):
    require(valid, 409, "ACCOUNT_STORE")


def _catalog(db):
    return [
        tuple(r) for r in db.execute("select type,name,tbl_name,sql from sqlite_schema order by type,name")
    ]


def _reference(version):
    with closing(sqlite3.connect(":memory:")) as ref:
        for ddl in _SCHEMA:
            ref.execute(ddl)
        if version:
            ref.execute(_FORMAT)
        return _catalog(ref)


def _binding(install):
    _expect(isinstance(install, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", install))


def _members(db):
    # Avoid letting "insert or ignore" repair a partially lost role table on startup.
    grants = roles.catalogue(db)
    _expect({key for key, role in grants.items() if role["builtin"]} == roles.BUILTIN.keys())
    for key, role in grants.items():
        if role["builtin"]:
            _expect((role["display"], role["permissions"]) == roles.BUILTIN[key])
        else:
            perms = roles.unique(role["permissions"], "ROLE")
            _expect(set(perms) <= roles.PERMISSIONS.keys() and "accounts" not in perms)
        _expect(type(role["revision"]) is int and role["revision"] > 0)
    has_admin = False
    for row in db.execute("select * from accounts"):
        user = row["username"]
        _expect(roles.username(user) == user)
        _expect(isinstance(row["salt"], bytes) and len(row["salt"]) == 16)
        _expect(isinstance(row["verifier"], bytes) and len(row["verifier"]) == 32)
        _expect(row["enabled"] in (0, 1) and row["must_change"] in (0, 1))
        _expect(type(row["revision"]) is int and row["revision"] > 0)
        ids = roles.assigned(db, user)
        roles.role_permissions(ids, grants)
        if "ADMIN" in ids:
            _expect(row["expires_at"] is None)
            has_admin = has_admin or bool(row["enabled"])
    # An initialized store must not return to initial setup after a partial deletion.
    users = bool(db.execute("select 1 from accounts limit 1").fetchone())
    setup = db.execute("select count(*) from audit where action='setup'").fetchone()[0]
    _expect((users and has_admin and setup == 1) or (not users and setup == 0))


def _validate(db, install, legacy):
    version = db.execute("pragma user_version").fetchone()[0]
    _expect(version == VERSION or (version == 0 and legacy))
    _expect(_catalog(db) == _reference(version))
    _expect([r[0] for r in db.execute("pragma integrity_check")] == ["ok"])
    _expect(db.execute("pragma foreign_key_check").fetchone() is None)
    if version:
        rows = db.execute("select * from storage_format").fetchall()
        _expect(len(rows) == 1 and rows[0]["singleton"] == 1 and rows[0]["version"] == VERSION)
        _binding(rows[0]["install"])
        _expect(install is None or rows[0]["install"] == install)
    _members(db)
    return version


def _run(path, install, *, write, legacy):
    try:
        if write or install is not None:
            _binding(install)
        path = Path(path)
        _expect(
            path.is_file() and not path.is_symlink() and not path.is_junction() and path.stat().st_size > 0
        )
        # rw never creates a missing database and permits SQLite's hot-journal recovery.
        uri = path.resolve().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("pragma trusted_schema=off")
            db.execute("pragma foreign_keys=on")
            if not write:
                db.execute("pragma query_only=on")
            db.execute("begin immediate" if write else "begin")
            version = _validate(db, install, legacy)
            if write and version == 0:
                db.execute(_FORMAT)
                db.execute("insert into storage_format values (1,?,?,?)", (install, VERSION, utc(now())))
                db.execute("pragma user_version=1")
                _validate(db, install, False)
    except (sqlite3.Error, OSError, TypeError, ValueError, Problem, RecursionError, OverflowError) as exc:
        raise Problem(409, "ACCOUNT_STORE") from exc


def migrate(path: Path, install: str, *, allow_legacy: bool) -> None:
    """Adopt only an exact v0 account database, never rebind an existing installation."""
    _run(path, install, write=True, legacy=allow_legacy is True)


def check(path: Path, install: str | None = None) -> None:
    """Without an installation ID a valid unversioned database can also be inspected."""
    _run(path, install, write=False, legacy=install is None)

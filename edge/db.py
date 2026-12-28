"""SQLite connections are short lived. Stop the station writer before migration."""

import hashlib
import json
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

_writer = threading.RLock()
SQL = Path(__file__).resolve().parents[1] / "db/edge"


@contextmanager
def connect(path):
    # One station process and one serialized writer, including schema upgrades.
    with _writer, _connection(path) as c:
        yield c


@contextmanager
def _connection(path):
    c = sqlite3.connect(path, timeout=5)
    try:
        c.execute("PRAGMA foreign_keys=ON")
        if c.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise RuntimeError("WAL unavailable")
        c.execute("PRAGMA synchronous=FULL")
        if c.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise RuntimeError("FK disabled")
        with c:
            yield c
    finally:
        c.close()


def check(c):
    if (
        c.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
        or c.execute("PRAGMA foreign_key_check").fetchone()
    ):
        raise RuntimeError("SQLite integrity check")


def inventory(c, root):
    files = []
    for rel, size, expected, state in c.execute(
        "select rel_path,file_size,sha256,state from local_asset order by rel_path"
    ):
        file = (root / rel).resolve()
        if not file.is_relative_to(root.resolve()) or not file.is_file() or state in {"EXPECTED", "CLOSED"}:
            raise RuntimeError("unfinished or missing asset")
        with file.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        if (size is not None and size != file.stat().st_size) or expected != digest:
            raise RuntimeError("asset mismatch")
        files.append(dict(rel_path=rel, size=file.stat().st_size, sha256=digest))
    n = c.execute("select count(*) from transfer where state!='VERIFIED'").fetchone()[0]
    return dict(backlog=n, files=files)


def apply_version(c, v):
    sql = (SQL / f"{v:03}.sql").read_text("utf8")
    c.executescript(sql.rsplit("COMMIT;", 1)[0])
    check(c)
    if c.execute("pragma user_version").fetchone()[0] != v:
        raise RuntimeError("migration version")


def inspect_database(path: Path):
    uri = path.resolve(strict=True).as_uri() + "?mode=ro"
    c = sqlite3.connect(uri, uri=True)
    try:
        c.execute("pragma query_only=on")
        check(c)
        return {"version": c.execute("pragma user_version").fetchone()[0], **inventory(c, path.parent)}
    finally:
        c.close()


def migrate(path: Path, target=12):
    if target not in (11, 12):
        raise ValueError(target)
    path.parent.mkdir(exist_ok=True, parents=True)
    backup = None
    with connect(path) as c:
        cur = c.execute("PRAGMA user_version").fetchone()[0]
        if cur not in (0, 11, 12) or cur > target:
            raise RuntimeError("unsupported schema")
        if not cur and c.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
            raise RuntimeError("unknown database")
        check(c)
        before: dict = {}
        if cur == 11 and target > 11:
            if c.execute(
                "select 1 from local_session where state in ('STARTING','RECORDING','CLOSING')"
            ).fetchone():
                raise RuntimeError("unfinished session")
            before = inventory(c, path.parent)
            backup = path.with_name(path.name + ".v11-" + uuid4().hex + ".bak")
            with connect(backup) as b:
                c.backup(b)
                check(b)
                if inventory(b, path.parent) != before:
                    raise RuntimeError("backup content mismatch")
                backup.with_suffix(".json").write_text(json.dumps(before, indent=2), encoding="utf8")
                with tempfile.TemporaryDirectory(dir=path.parent) as scratch:
                    with connect(Path(scratch) / "preview.db") as trial:
                        b.backup(trial)
                        apply_version(trial, 12)
                        if inventory(trial, path.parent) != before:
                            raise RuntimeError("preview content mismatch")
        for v in [11, 12]:
            if cur < v <= target:
                apply_version(c, v)
                if backup and inventory(c, path.parent) != before:
                    raise RuntimeError("upgrade content mismatch")
                c.commit()
    return backup

"""Encrypted WH1 backups, isolated restore and explicit handover."""

import argparse
import json
import os
import secrets
import sqlite3
import sys
import tempfile
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from cryptography.exceptions import InvalidTag

from core.common import Problem, require
from pilot import net_hub as hub
from pilot import net_wire as wire
from pilot import persist_archive as ar
from pilot.persist_service import locked

PENDING = "recovery.pending"
FORMAT = "ship-hub-backup/1"
CONFIG = "backup.json"
STATE = "backup-status.json"
OWNER = "owner.seal"


def guard(home, c):
    """Checked by every central transaction, including foreground and desktop clients."""
    marker = home / PENDING
    require(not marker.exists() and not marker.is_symlink(), 409, "DR_ISOLATED")
    if c.execute("select 1 from sqlite_schema where name='dr_recovery'").fetchone():
        latest = c.execute("select activated from dr_recovery order by rowid desc limit 1").fetchone()
        require(latest and latest[0] > 0, 409, "DR_ISOLATED")


def _path(path):
    wire.private_path(path)
    require(not any(p.is_reserved() for p in (path, *path.parents)), 422, "DR_PATH")
    return path


def _separate(*paths):
    resolved = [_path(p).resolve() for p in paths]
    for i, first in enumerate(resolved):
        for second in resolved[:i]:
            require(not first.is_relative_to(second) and not second.is_relative_to(first), 409, "DR_PATH")


def _write_new(path, content):
    with _path(path).open("xb") as out:
        out.write(content)
        out.flush()
        os.fsync(out.fileno())


def _secret(key, expected=None):
    require(_path(key).is_file() and key.stat().st_size == 32, 409, "DR_KEY")
    secret = key.read_bytes()
    require(len(secret) == 32 and (not expected or sha256(secret).hexdigest() == expected), 409, "DR_KEY")
    return secret


def _no_rotation(home):
    require(not _path(home / "rotate.pending").exists(), 409, "DR_ROTATING")


@contextmanager
def _exclusive(home):
    require(_path(home).is_dir() and _path(home / hub.DB).is_file(), 409, "DR_DATABASE")
    folder = _path(home / ".backup-work")
    _path(folder / "identity.lock")
    try:
        with locked(folder):
            yield folder
    except RuntimeError as exc:
        raise Problem(409, "DR_BUSY") from exc


def _policy(interval, keep):
    require(type(interval) is int and 10 <= interval <= 86400, 422, "DR_INTERVAL")
    require(type(keep) is int and 2 <= keep <= 120, 422, "DR_KEEP")


def configure(home, vault, key, interval=900, keep=14, ledger=None):
    """Generate a portable key once. No key or prior snapshot is replaced."""
    _policy(interval, keep)
    _separate(home, vault, key)
    if ledger is None:
        ledger = vault.with_name(vault.name + "-ledger")
    _separate(home, vault, key, ledger)
    with _exclusive(home):
        _no_rotation(home)
        with hub.transaction(home) as c:
            guard(home, c)
        require(not _path(home / CONFIG).exists() and not _path(home / STATE).exists(), 409, "DR_CONFIG")
        require(key.parent.is_dir() and not key.exists(), 409, "DR_KEY")
        require(
            vault.parent.is_dir() and (not vault.exists() or vault.is_dir() and not any(vault.iterdir())),
            409,
            "DR_VAULT",
        )
        require(ledger.parent.is_dir() and not ledger.exists(), 409, "DR_LEDGER")
        ledger.mkdir()
        vault.mkdir(exist_ok=True)
        secret, owner = secrets.token_bytes(32), uuid4().hex
        _write_new(key, secret)
        _write_new(vault / OWNER, ar.seal(secret, FORMAT, owner.encode("ascii")))
        cfg = dict(
            version=FORMAT,
            vault=str(vault),
            key=str(key),
            interval=interval,
            keep=keep,
            owner=owner,
            key_sha256=sha256(secret).hexdigest(),
        )
        cfg["ledger"] = str(ledger)
        ar.atomic(home / CONFIG, ar.encode(cfg))
        return status(home)


def _config(home):
    cfg = wire.load(_path(home / CONFIG))
    require(
        set(cfg) == {"ledger", "version", "vault", "key", "interval", "keep", "owner", "key_sha256"}
        and cfg["version"] == FORMAT
        and wire.hexkey(cfg["owner"], 32)
        and wire.hexkey(cfg["key_sha256"])
        and all(isinstance(cfg[k], str) for k in ("key", "vault")),
        409,
        "DR_CONFIG",
    )
    if "ledger" in cfg:
        require(isinstance(cfg["ledger"], str), 409, "DR_LEDGER")
        ledger = Path(cfg["ledger"])
        _separate(home, Path(cfg["vault"]), Path(cfg["key"]), ledger)
    _policy(cfg["interval"], cfg["keep"])
    return cfg


def _vault(home, cfg):
    key, vault = Path(cfg["key"]), Path(cfg["vault"])
    _separate(home, vault, key)
    if "ledger" in cfg:
        require(_path(Path(cfg["ledger"])).is_dir(), 409, "DR_LEDGER")
    secret = _secret(key, cfg["key_sha256"])
    owner = _path(vault / OWNER)
    require(owner.is_file() and owner.stat().st_size == 60, 409, "DR_VAULT")
    require(ar.unseal(secret, FORMAT, owner.read_bytes()) == cfg["owner"].encode("ascii"), 409, "DR_VAULT")
    return vault, secret


def _counter(value):
    return type(value) is int and 0 <= value < 2**53


def _state(home, cfg):
    path = _path(home / STATE)
    if not path.exists():
        return dict(
            owner=cfg["owner"],
            archive="",
            last_success=0,
            attempted=0,
            next_due=0,
            failures=0,
            error="",
            warnings=0,
            sequence=0,
            receipts=0,
            pending=0,
            bytes=0,
        )
    saved = wire.load(path)
    nums = {
        "last_success",
        "attempted",
        "next_due",
        "failures",
        "warnings",
        "sequence",
        "receipts",
        "pending",
        "bytes",
    }
    require(
        set(saved) == nums | {"owner", "archive", "error"}
        and all(_counter(saved[k]) for k in nums)
        and saved["owner"] == cfg["owner"]
        and (wire.hexkey(saved["archive"], 32) or saved["archive"] == "")
        and isinstance(saved["error"], str)
        and len(saved["error"]) <= 64,
        409,
        "DR_STATUS",
    )
    return saved


def _view(cfg, state, created=False):
    return dict(**state, enabled=True, created=created, interval=cfg["interval"], keep=cfg["keep"])


def status(home):
    require(_path(home).is_dir(), 409, "DR_PATH")
    if not _path(home / CONFIG).exists():
        return dict(
            enabled=False, created=False, failures=0, error="", last_success=0, next_due=0, archive=""
        )
    cfg = _config(home)
    return _view(cfg, _state(home, cfg))


def tune(home, interval, keep):
    _policy(interval, keep)
    with _exclusive(home):
        cfg = _config(home)
        _vault(home, cfg)
        cfg.update(interval=interval, keep=keep)
        ar.atomic(home / CONFIG, ar.encode(cfg))
        return status(home)


def _index(archive, secret):
    ident = _path(archive).name
    require(wire.hexkey(ident, 32) and archive.is_dir(), 409, "DR_ARCHIVE")
    require({p.name for p in archive.iterdir()} == {"0", "index"}, 409, "DR_ARCHIVE")
    payload = _path(archive / "0")
    index = _path(archive / "index")
    require(
        index.is_file() and index.stat().st_size <= wire.MAX_BYTES and payload.is_file(), 409, "DR_ARCHIVE"
    )
    doc = ar.read(index, secret, ar.FORMAT + ident)
    require(isinstance(doc, dict) and set(doc) == {"info", "listing"}, 409, "DR_ARCHIVE")
    info, listing = doc["info"], doc["listing"]
    nums = {"at", "sequence", "receipts", "pending", "revision"}
    require(
        isinstance(info, dict)
        and set(info) == nums | {"id", "owner", "format", "fingerprint", "ledger_sha256"}
        and info["id"] == ident
        and wire.hexkey(info["ledger_sha256"])
        and info["format"] == FORMAT
        and wire.hexkey(info["owner"], 32)
        and wire.hexkey(info["fingerprint"])
        and all(_counter(info[k]) for k in nums),
        409,
        "DR_ARCHIVE",
    )
    require(
        isinstance(listing, list)
        and len(listing) == 1
        and isinstance(listing[0], list)
        and len(listing[0]) == 3
        and listing[0][0] == hub.DB
        and _counter(listing[0][1])
        and wire.hexkey(listing[0][2]),
        409,
        "DR_ARCHIVE",
    )
    size = listing[0][1]
    require(
        size > 0 and payload.stat().st_size == size + 28 * ((size + ar.BLOCK - 1) // ar.BLOCK),
        409,
        "DR_ARCHIVE",
    )
    return info


def witness(home):
    """Cheap service readiness check. Full payload authentication is done by verify."""
    try:
        cfg = _config(home)
        vault, secret = _vault(home, cfg)
        saved = _state(home, cfg)
        if saved["archive"]:
            path = vault / saved["archive"]
            info = _index(path, secret)
            reference = _path(Path(cfg["ledger"]) / (saved["archive"] + ".json"))
            require(
                reference.is_file()
                and reference.stat().st_size <= 64 * 1024 * 1024
                and ar.hashfile(reference) == info["ledger_sha256"],
                409,
                "DR_LEDGER",
            )
            require(
                info["owner"] == cfg["owner"]
                and info["at"] == saved["last_success"]
                and all(saved[k] == info[k] for k in ("sequence", "receipts", "pending"))
                and (path / "index").stat().st_size + (path / "0").stat().st_size == saved["bytes"],
                409,
                "DR_STATUS",
            )
        else:
            require(not saved["last_success"] and not saved["sequence"], 409, "DR_STATUS")
        return _view(cfg, saved)
    except (OSError, TypeError, InvalidTag, ValueError, KeyError) as exc:
        raise Problem(409, "DR_WITNESS") from exc


def _extract(archive, secret, target):
    from pilot import dr_archive_db as checks

    try:
        info = _index(archive, secret)
        require(ar.unpack(archive, secret, info["id"], target) == info, 409, "DR_ARCHIVE")
        with checks.database(target / hub.DB) as c:
            audit = checks.inspect(c)
        require(all(info[k] == v for k, v in audit.items()), 409, "DR_ARCHIVE")
        return info
    except (InvalidTag, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        raise Problem(409, "DR_ARCHIVE") from exc


def verify(archive, key):
    _separate(archive, key)
    with tempfile.TemporaryDirectory(prefix="wh1-proof-") as scratch:
        info = _extract(archive, _secret(key), Path(scratch))
    return dict(**info, verified=True, archive_id=info["id"])


def _retain(vault, secret, cfg, new_id):
    """Only remove fully authenticated older records from this particular vault."""
    valid = []
    warnings = 0
    for folder in vault.iterdir():
        if not wire.hexkey(folder.name, 32):
            continue
        try:
            info = _index(folder, secret)
            require(info["owner"] == cfg["owner"], 409, "DR_VAULT")
            valid.append((info["sequence"], info["id"]))
        except (OSError, InvalidTag, ValueError, TypeError, KeyError, Problem):
            warnings += 1
    # Verify retained records as well. Never discard a good fallback because
    # a newer archive has an intact header but a damaged or incomplete block.
    remaining = cfg["keep"]
    for _, ident in sorted(valid, key=lambda x: (x[1] == new_id, x[0], x[1]), reverse=True):
        folder = vault / ident
        try:
            ar.unpack(folder, secret, ident)
            if remaining:
                remaining -= 1
                continue
            _path(folder / "0").unlink()
            _path(folder / "index").unlink()
            folder.rmdir()
        except (OSError, InvalidTag, ValueError, TypeError, KeyError, Problem):
            warnings += 1
    return warnings


def _create(home, folder, cfg, state, at):
    from pilot import dr_archive_db as checks

    vault, secret = _vault(home, cfg)
    _no_rotation(home)
    source = _path(home / hub.DB)
    hub._check_sidecars(source)
    with checks.database(source) as live:
        guard(home, live)
    pin = hub.profile(home)["fingerprint"]
    ident = uuid4().hex
    with tempfile.TemporaryDirectory(dir=folder, prefix="snapshot-") as temp:
        path = Path(temp) / hub.DB
        ar.snapshot(source, path)
        with checks.database(path) as c:
            audit = checks.inspect(c)
        _no_rotation(home)
        require(pin == audit["fingerprint"] == hub.profile(home)["fingerprint"], 409, "DR_ROTATING")
        info = dict(
            id=ident, format=FORMAT, owner=cfg["owner"], at=at, sequence=state["sequence"] + 1, **audit
        )
        from pilot.dr_audit import write_index

        reference = _path(Path(cfg["ledger"]) / (ident + ".json"))
        with checks.database(path) as c:
            info["ledger_sha256"] = write_index(c, audit, reference)["sha256"]
        size = ar.pack(vault, secret, info, [(hub.DB, path)])
    return dict(
        archive=ident,
        bytes=size,
        sequence=info["sequence"],
        receipts=info["receipts"],
        pending=info["pending"],
        warnings=_retain(vault, secret, cfg, ident),
    )


def _attempt(home, manual):
    with _exclusive(home) as folder:
        cfg = _config(home)
        state = _state(home, cfg)
        at = hub.seconds()
        due = min(state["next_due"], state["attempted"] + cfg["interval"])
        if not manual and state["attempted"] <= at < due:
            return _view(cfg, state)
        state["attempted"] = at
        path = _path(home / STATE)
        try:
            record = _create(home, folder, cfg, state, at)
        except (OSError, Problem, sqlite3.Error, InvalidTag, TypeError, ValueError, KeyError) as exc:
            state["failures"] += 1
            code = exc.code if isinstance(exc, Problem) else "DR_BACKUP"
            delay = min(5 * 2 ** min(6, state["failures"] - 1), cfg["interval"], 300)
            state.update(error=code, next_due=at + delay)
            ar.atomic(path, ar.encode(state))
            if manual:
                raise Problem(409, code) from exc
            return _view(cfg, state)
        state.update(**record, last_success=at, error="", failures=0, next_due=at + cfg["interval"])
        ar.atomic(path, ar.encode(state))
        return _view(cfg, state, True)


def backup(home):
    return _attempt(home, True)


def tick(home):
    if not _path(home / CONFIG).exists():
        return status(home)
    try:
        return _attempt(home, False)
    except Problem as exc:
        if exc.code != "DR_BUSY":
            raise
        return dict(status(home), busy=True)


def restore(archive, key, home, host="127.0.0.1", port=hub.PORT):
    from pilot import dr_archive_db as checks

    _separate(archive, key, home)
    wire.address(host, port)
    require(home.parent.is_dir() and not home.exists(), 409, "DR_TARGET")
    with tempfile.TemporaryDirectory(dir=home.parent, prefix=".wh1-restore-") as temp:
        stage = Path(temp) / "isolated"
        stage.mkdir()
        # A staged or interrupted directory must never become a second online hub.
        _write_new(stage / PENDING, b"{}")
        _write_new(stage / "recovered.flag", b"WH1")
        info = _extract(archive, _secret(key), stage)
        result = checks.prepare(stage, info, host, port)
        marker = dict(
            **result,
            archive_id=info["id"],
            isolated=True,
            source_at=info["at"],
            source_revision=info["revision"],
            ledger_sha256=info["ledger_sha256"],
            database_sha256=ar.hashfile(stage / hub.DB),
        )
        ar.atomic(stage / PENDING, ar.encode(marker))
        require(not _path(home).exists(), 409, "DR_TARGET")
        stage.rename(home)
    return marker


def activate(home, archive_id, operator, reason, *, source_offline=False, reconciled=False):
    from pilot import dr_archive_db as checks

    require(source_offline is True and reconciled is True, 409, "DR_ACK")
    require(
        wire.hexkey(archive_id, 32)
        and isinstance(operator, str)
        and operator.isprintable()
        and 1 <= len(operator.strip()) <= len(operator) <= 64
        and isinstance(reason, str)
        and reason.isprintable()
        and 4 <= len(reason.strip()) <= len(reason) <= 200,
        422,
        "DR_ACK",
    )
    require(_path(home).is_dir() and _path(home / PENDING).is_file(), 409, "DR_ISOLATED")
    _no_rotation(home)
    _path(home / "identity.lock")
    with locked(home):
        marker = wire.load(home / PENDING)
        from pilot.dr_audit import guard_report

        guard_report(home, archive_id)
        require(
            marker.get("archive_id") == archive_id and marker.get("isolated") is True, 409, "DR_ISOLATED"
        )
        cfg = checks.certificate(home)
        db = _path(home / hub.DB)
        hub._check_sidecars(db)
        digest = ar.hashfile(db)
        require(marker.get("fingerprint") == cfg["fingerprint"], 409, "DR_ISOLATED")
        with checks.database(db, write=True) as c:
            row = c.execute("select * from dr_recovery order by rowid desc limit 1").fetchone()
            require(
                row
                and row["archive"] == archive_id
                and row["destination"] == cfg["fingerprint"]
                and not c.execute("select 1 from hub_bind").fetchone(),
                409,
                "DR_ISOLATED",
            )
            report = checks.inspect(c, allow_pending=True)
            require(all(marker.get(k) == v for k, v in report.items()), 409, "DR_ISOLATED")
            if row["activated"]:
                # A crash between COMMIT and marker removal permits exactly this retry.
                require(row["operator"] == operator and row["reason"] == reason, 409, "DR_ACK")
            else:
                require(digest == marker.get("database_sha256"), 409, "DR_ISOLATED")
                stamp = hub.seconds()
                require(stamp >= row["restored"], 409, "DR_CLOCK")
                c.execute(
                    "update dr_recovery set activated=?,operator=?,reason=? where archive=?",
                    (stamp, operator, reason, archive_id),
                )
                c.execute("insert into hub_log values(?,?,?,?)", (stamp, "activate", "WH1", archive_id))
        _path(home / PENDING).unlink()
    return dict(**report, isolated=False, archive_id=archive_id, activated=True)


def _parser():
    parser = argparse.ArgumentParser(description="WH1 中央库备份与隔离交接")
    commands = parser.add_subparsers(dest="op", required=True)
    for op in ("configure", "tune", "status", "backup", "verify", "restore", "activate"):
        sub = commands.add_parser(op)
        if op != "verify":
            sub.add_argument("--home", type=Path, required=True)
        if op in ("configure", "verify", "restore"):
            sub.add_argument("--key", type=Path, required=True)
        if op in ("verify", "restore"):
            sub.add_argument("--archive", type=Path, required=True)
        if op == "configure":
            sub.add_argument("--vault", type=Path, required=True)
            sub.add_argument("--ledger", type=Path)
        if op in ("configure", "tune"):
            sub.add_argument("--interval", type=int, default=900, required=op == "tune")
            sub.add_argument("--keep", type=int, default=14, required=op == "tune")
        if op == "restore":
            sub.add_argument("--host", default="127.0.0.1")
            sub.add_argument("--port", type=int, default=hub.PORT)
        if op == "activate":
            for arg in ("--archive-id", "--operator", "--reason"):
                sub.add_argument(arg, required=True)
            for arg in ("--source-offline", "--reconciled"):
                sub.add_argument(arg, action="store_true", required=True)
    return parser


def main():
    args = vars(_parser().parse_args())
    command = {f.__name__: f for f in (configure, tune, status, backup, verify, restore, activate)}[
        args.pop("op")
    ]
    try:
        report = command(**args)
        print(json.dumps(report, ensure_ascii=False), flush=True)
        return 0
    except (Problem, OSError, RuntimeError, sqlite3.Error, ValueError, KeyError, InvalidTag) as exc:
        print("操作失败", exc.code if isinstance(exc, Problem) else "DR_OPERATION", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

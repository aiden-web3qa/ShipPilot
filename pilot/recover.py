"""Offline operator console. Does not require a healthy active PostgreSQL cluster."""

import argparse
import json
import os
import secrets
from getpass import getpass
from pathlib import Path

from core.common import Problem, require
from pilot import persist_archive as ar
from pilot.accounts import Accounts
from pilot.persist_check import check_accounts, comparable, crosscheck
from pilot.persist_service import Repository, guard, home_path, locked, open_generation


def inspect_bundle(bundle, key_file, output):
    """Recover to a new, unserved directory even after the original disk was lost."""
    for path in (bundle, key_file):
        ar.safe(path)
    ident = ar.valid_id(bundle.name)
    key = key_file.read_bytes()
    guard(len(key) == 32, "KEY")
    guard(not output.exists() and not output.resolve().is_relative_to(bundle.resolve()), "OUTPUT_EXISTS")
    # Validate all GCM tags, lengths and checksums before opening any databases.
    ar.unpack(bundle, key, ident)
    output.mkdir(parents=True, exist_ok=False)
    ar.atomic(output / "ISOLATED", b"Inspection only. Do not switch to this directory.")
    info = ar.unpack(bundle, key, ident, output)
    check_accounts(output / "accounts.sqlite3", info["install"])
    secret = secrets.token_hex(32)
    ar.store(output / "inspection.bin", key, "inspection", dict(password=secret, id=ident))
    with open_generation(output, key, secret, restore=output / "postgres") as env:
        state = crosscheck(env)
        guard(comparable(state) == comparable(info["checks"]), "RECOVERY_MISMATCH")
    result = dict(isolated=True, id=ident, at=info["at"], checks=state)
    ar.atomic(output / "verified.json", ar.encode(result))
    return result


def offline(repo, operation, username, password, ident=None, reason=None):
    guard(repo.accounts.is_file(), "ACCOUNT_STORE")
    check_accounts(repo.accounts, repo.data["install"])
    directory = Accounts(repo.accounts)
    actor, token = directory.dispatch("login", dict(username=username, password=password))
    try:
        require(not actor["must_change"] and actor["roles"] == ["ADMIN"], 403, "ACCOUNT_DENIED")
        if operation == "list":
            return repo.state()
        repo.decide(dict(action=operation, id=ident, reason=reason), actor, offline=True)
        return dict(action=operation, id=ident, pending=repo.pending(), drill=repo.get(ident)["drill"])
    finally:
        directory.dispatch("logout", {}, token or "")


def main():
    parser = argparse.ArgumentParser(description="关闭工作台后运行。复核通过后，下次正常启动时执行恢复。")
    ops = parser.add_subparsers(dest="action", required=True)
    for name in ("list", "verify", "drill", "request", "approve", "cancel"):
        p = ops.add_parser(name)
        p.add_argument("username")
        if name != "list":
            p.add_argument("id")
        if name in ("request", "approve", "cancel"):
            p.add_argument("--reason", required=True)
    check = ops.add_parser("inspect", help="使用单独保管的密钥在新目录隔离重建，不启动工作台。")
    for field in ("bundle", "key", "destination"):
        check.add_argument(field, type=Path)
    args = parser.parse_args()
    try:
        if args.action == "inspect":
            result = inspect_bundle(args.bundle, args.key, args.destination)
        else:
            home = home_path()
            guard((home / "storage.bin").is_file(), "MISSING_CONTROL")
            with locked(home):
                repo = Repository(home, os.getenv("SHIP_BACKUP_DIR") or None)
                result = offline(
                    repo,
                    args.action,
                    args.username,
                    getpass("管理员密码（不回显） "),
                    getattr(args, "id", None),
                    getattr(args, "reason", None),
                )
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except Exception as exc:
        code = exc.code if isinstance(exc, Problem) else type(exc).__name__
        raise SystemExit(f"离线操作未完成（{code}）。保留原目录和备份，检查账号、路径及密钥。") from None


if __name__ == "__main__":
    main()

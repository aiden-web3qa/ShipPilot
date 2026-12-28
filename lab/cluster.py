"""Loopback-only disposable PostgreSQL. No service installation or access to existing databases."""

import csv
import os
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

from psycopg.conninfo import make_conninfo

ROOT = Path(__file__).resolve().parents[1]


def executable(name):
    suffix = ".exe" if os.name == "nt" else ""
    configured = os.environ.get("P1_PG_BIN")
    if configured:
        return str(Path(configured).resolve(strict=True) / (name + suffix))
    local = ROOT / "node_modules/@embedded-postgres/windows-x64/native/bin" / (name + suffix)
    if local.is_file():
        return str(local)
    found = shutil.which(name)
    if found:
        return found
    raise RuntimeError("请设置 P1_PG_BIN 指向 PostgreSQL bin 目录，Windows x64 也可先执行 npm ci。")


def run(name, *args):
    with tempfile.TemporaryFile() as output:
        cp = subprocess.run(
            [executable(name), *map(str, args)],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            timeout=40,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if cp.returncode:
            output.seek(0)
            raise RuntimeError(name + " " + output.read().decode("utf8", "replace")[-1800:])


def runner_access(directory):
    """initdb drops the Administrators SID. Keep its own account on fresh CI directories."""
    if not (
        os.name == "nt"
        and os.environ.get("GITHUB_ACTIONS") == "true"
        and os.environ.get("RUNNER_OS") == "Windows"
    ):
        return False
    directory = Path(directory)
    if directory.is_symlink() or directory.is_junction() or any(directory.iterdir()):
        raise RuntimeError("Expected an empty test directory")
    path = directory.resolve(strict=True)
    allowed = [Path(tempfile.gettempdir()).resolve(), Path(os.environ["RUNNER_TEMP"]).resolve()]
    if not any(parent in path.parents for parent in allowed):
        raise RuntimeError("Database test directory outside runner temporary storage")
    system = Path(os.environ["SystemRoot"]) / "System32"
    account = subprocess.check_output([system / "whoami.exe", "/user", "/fo", "csv", "/nh"], timeout=10)
    sid = next(csv.reader(account.decode("ascii", "replace").splitlines()))[-1]
    if not re.fullmatch(r"S-1-5-21-(?:[0-9]+-){3}[0-9]+", sid):
        raise RuntimeError("Expected a Windows user SID")
    subprocess.run(
        [system / "icacls.exe", path, "/grant:r", f"*{sid}:(OI)(CI)M"],
        check=True,
        timeout=15,
        capture_output=True,
    )
    return True


@contextmanager
def temporary():
    with tempfile.TemporaryDirectory(prefix="ship-pg-", ignore_cleanup_errors=True) as wd:
        d = Path(wd)
        runner_access(d)
        data = d / "data"
        passwd = d / "pw"
        pwd = secrets.token_hex(24)
        passwd.write_text(pwd + "\n", encoding="ascii")
        run(
            "initdb",
            "-D",
            data,
            "--auth=scram-sha-256",
            "--username=ship_owner",
            "--pwfile",
            passwd,
            "--locale=C",
            "--encoding=UTF8",
            "--no-sync",
        )
        passwd.unlink()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        with (data / "postgresql.conf").open("a", encoding="utf8") as cfg:
            cfg.write(
                f"\nlisten_addresses='127.0.0.1'\nport={port}\nunix_socket_directories=''\nlog_min_error_statement=panic\n"
            )
        try:
            run("pg_ctl", "-D", data, "-l", d / "server.log", "-w", "start")
            yield make_conninfo(
                host="127.0.0.1",
                port=port,
                dbname="postgres",
                user="ship_owner",
                password=pwd,
                connect_timeout=5,
            )
        finally:
            if (data / "postmaster.pid").exists():
                run("pg_ctl", "-D", data, "-m", "fast", "-w", "stop")

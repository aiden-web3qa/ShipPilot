"""Private persistent PostgreSQL process. The caller holds the exclusive data-root lock."""

import json
import os
import re
import socket
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg.conninfo import make_conninfo

from lab.cluster import executable, run, runner_access
from pilot.persist_pg_data import dump, restore, verify
from pilot.persist_pg_schema import VERSION, migrate

__all__ = ["VERSION", "cluster", "dump", "migrate", "restore", "verify"]


def _init(root, data, secret):
    if any(root.iterdir()):
        raise RuntimeError("PG_CLUSTER_INCOMPLETE")
    # Never put a password in command arguments, the manifest or the server log.
    with tempfile.TemporaryDirectory(prefix="init-secret-") as temp:
        if runner_access(root):
            # initdb's restricted Windows child cannot stat every intermediate
            # generation directory. Give it a fresh leaf, without opening the
            # installation, its parent folders or any existing database.
            data.mkdir(mode=0o700)
            runner_access(data)
        runner_access(Path(temp))
        passwd = Path(temp) / "pw"
        passwd.write_bytes(secret.encode("utf8") + b"\n")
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
            "--data-checksums",
        )
    with (data / "postgresql.conf").open("a", encoding="utf8") as f:
        f.write(
            "\nlisten_addresses='127.0.0.1'\nunix_socket_directories=''\nlog_min_error_statement=panic\n"
            "fsync=on\nsynchronous_commit=on\nfull_page_writes=on\npassword_encryption='scram-sha-256'\n"
        )
        f.flush()
        os.fsync(f.fileno())


def _major():
    cp = subprocess.run(
        [executable("postgres"), "--version"],
        check=True,
        stdout=subprocess.PIPE,
        timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    match = re.search(rb"PostgreSQL\)\s+(\d+)", cp.stdout)
    if not match:
        raise RuntimeError("PG_BINARY_VERSION")
    return match[1].decode()


def _existing_port(data):
    pid = data / "postmaster.pid"
    if not pid.exists():
        return None
    result = subprocess.run(
        [executable("pg_ctl"), "-D", str(data), "status"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode == 3:  # stale pid after power cut; PostgreSQL performs its own crash recovery
        return None
    lines = pid.read_bytes().splitlines()
    if result.returncode or len(lines) < 4 or not lines[3].isdigit():
        raise RuntimeError("PG_UNCONFIRMED_PROCESS")
    return int(lines[3])


def _authenticate(owner, data):
    try:
        with psycopg.connect(owner) as c:
            row = c.execute("""select current_setting('data_directory'),system_identifier::text,
              current_setting('listen_addresses'),current_setting('fsync'),
              current_setting('synchronous_commit'),current_setting('full_page_writes'),
              current_setting('data_checksums'),current_setting('password_encryption')
              from pg_control_system()""").fetchone()
            if (
                not row
                or Path(row[0]).resolve() != data
                or row[2:] != ("127.0.0.1", "on", "on", "on", "on", "scram-sha-256")
            ):
                raise RuntimeError("PG_CLUSTER_IDENTITY")
            return row[1]
    except psycopg.Error as exc:
        raise RuntimeError("PG_CLUSTER_LOGIN") from exc


@contextmanager
def cluster(root: Path, secret: str):
    if not isinstance(secret, str) or not secret or any(c in secret for c in "\r\n\0"):
        raise ValueError("PG_SECRET")
    root = Path(root)
    if root.is_symlink() or root.is_junction():
        raise RuntimeError("PG_ROOT_LINK")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root = root.resolve()
    data = root / "data"
    marker = root / "cluster.json"
    fresh = not marker.exists()
    if fresh:
        _init(root, data, secret)
    if any(p.is_symlink() or p.is_junction() for p in (data, marker, data / "PG_VERSION")):
        raise RuntimeError("PG_ROOT_LINK")
    if not (data / "PG_VERSION").is_file():
        raise RuntimeError("PG_CLUSTER_INCOMPLETE")
    major = (data / "PG_VERSION").read_text("ascii").strip()
    if major != _major():
        raise RuntimeError("PG_MAJOR_VERSION")
    saved = None
    if not fresh:
        try:
            saved = json.loads(marker.read_bytes())
        except ValueError as exc:
            raise RuntimeError("PG_CLUSTER_INCOMPLETE") from exc
        if not isinstance(saved, dict) or saved.get("major") != major or not saved.get("system_identifier"):
            raise RuntimeError("PG_CLUSTER_INCOMPLETE")
    port = _existing_port(data)
    started = port is None
    if started:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        run("pg_ctl", "-D", data, "-l", root / "server.log", "-o", f"-p {port}", "-w", "start")
    owner = make_conninfo(
        host="127.0.0.1",
        port=port,
        dbname="postgres",
        user="ship_owner",
        password=secret,
        connect_timeout=5,
    )
    authenticated = False
    try:
        identity = {"major": major, "system_identifier": _authenticate(owner, data)}
        if fresh:
            tmp = root / "cluster.new"
            with tmp.open("x", encoding="utf8") as f:
                json.dump(identity, f)
                f.flush()
                os.fsync(f.fileno())
            tmp.replace(marker)
        elif saved != identity:
            raise RuntimeError("PG_CLUSTER_MISMATCH")
        authenticated = True
        yield owner
    finally:
        # An orphan from a terminated application belongs to us only after SCRAM, path and ID validation.
        if (started or authenticated) and (data / "postmaster.pid").exists():
            run("pg_ctl", "-D", data, "-m", "fast", "-w", "stop")

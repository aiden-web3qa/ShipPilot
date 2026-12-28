"""In-place queue compatibility drill. Only bundled Python probes may be started."""

import json
import shutil
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core.common import Problem, digest, require
from edge.db import check, connect, inventory
from phase3 import reader

PROBE = Path(reader.__file__).resolve()
VERSIONS = ("1.1", "1.2")


def probe(path, version):
    res = subprocess.run(
        [sys.executable, "-I", str(PROBE), str(path), version], check=True, timeout=8, capture_output=True
    )
    return json.loads(res.stdout)


def package():
    return json.dumps(
        dict(version="1.2", reader=sha256(PROBE.read_bytes()).hexdigest(), queue=12), sort_keys=True
    ).encode()


class Update:
    def __init__(self, env):
        self.env = env
        signer = Ed25519PrivateKey.generate()
        self.key = signer.public_key()
        self.signature = signer.sign(package())
        with connect(env.edge) as c:
            c.execute(
                "create table if not exists release_journal(revision integer primary key,version text not null,outcome text not null,details text not null)"
            )
            c.execute(
                "create table if not exists release_request(actor text,idem text,request_hash text,response text,primary key(actor,idem))"
            )

    def status(self):
        with connect(self.env.edge) as c:
            last = c.execute(
                "select revision,version,outcome,details from release_journal order by revision desc limit 1"
            ).fetchone()
            active = c.execute(
                "select count(*) from local_session where state in ('STARTING','RECORDING','CLOSING')"
            ).fetchone()[0]
            backlog = c.execute("select count(*) from transfer where state!='VERIFIED'").fetchone()[0]
            rev, version, outcome, extra = last or (0, "1.1", "IDLE", "{}")
            return dict(
                **json.loads(extra),
                version=version,
                outcome=outcome,
                revision=rev,
                active=active,
                backlog=backlog,
                available_bytes=shutil.disk_usage(self.env.root).free,
                rollback="1.1",
                queue_schema=12,
                simulation=True,
            )

    def execute(self, action, revision, *, signature=None, actor="local", idem=None):
        require(action in ("TRY", "FAIL", "ROLLBACK") and type(revision) is int, 422, "BAD_UPGRADE")
        fp = digest([action, revision])
        with self.env.local.lock, connect(self.env.edge) as c:
            if idem:
                seen = c.execute(
                    "select request_hash,response from release_request where actor=? and idem=?",
                    (actor, idem),
                ).fetchone()
                if seen:
                    require(seen[0] == fp, 409, "IDEMPOTENCY_REUSE")
                    return json.loads(seen[1])
            s = self.status()
            require(revision == s["revision"], 409, "STALE_UPGRADE")
            if s["active"]:
                return {**s, "outcome": "WAIT_SEAL"}
            require((action == "ROLLBACK") == (s["version"] == "1.2"), 409, "VERSION_ORDER")
            try:
                self.key.verify(self.signature if signature is None else signature, package())
            except InvalidSignature as exc:
                raise Problem(409, "BAD_RELEASE") from exc
            size = self.env.edge.stat().st_size
            require(s["available_bytes"] > 2 * size + 4 * 1024**2, 409, "DISK")
            try:
                check(c)
                before = inventory(c, self.env.edge.parent)
            except (OSError, RuntimeError) as exc:
                raise Problem(409, "QUEUE_INCOMPLETE") from exc
            folder = self.env.root / "queue-backups"
            folder.mkdir(exist_ok=True)
            backup = folder / (uuid4().hex + ".db")
            restore = backup.with_suffix(".trial")
            with connect(backup) as b, connect(restore) as trial:
                c.backup(b)
                b.backup(trial)
                check(trial)
                require(inventory(trial, self.env.edge.parent) == before, 409, "RESTORE_MISMATCH")
                trial.execute("create table if not exists reader_extension(version text, checked integer)")
            restored = probe(restore, "1.1")
            old = probe(self.env.edge, s["version"])
            require(old == restored == reader.inspect(backup, "1.1"), 409, "READER_DIFFERENCE")
            target = "1.1" if action == "ROLLBACK" else "1.2"
            verdict = "SWITCHED" if target == "1.2" else "ROLLED_BACK"
            c.execute("create table if not exists reader_extension(version text, checked integer)")
            try:
                require(probe(restore, target) == old, 409, "READER_DIFFERENCE")
                candidate = probe(self.env.edge, "fail" if action == "FAIL" else target)
                require(candidate == old, 409, "READER_DIFFERENCE")
                fault = None
            except (subprocess.SubprocessError, ValueError, Problem):
                target = s["version"]
                require(probe(self.env.edge, target) == old, 409, "NO_HEALTHY_READER")
                verdict = "ROLLED_BACK" if target == "1.1" else "KEPT_CURRENT"
                fault = "PROBE_FAILED"
            info = dict(
                signature="SIM_VERIFIED",
                matched=True,
                restorable=True,
                queue_hash=digest(old),
                asset_count=len(before["files"]),
                reason=fault,
                checks=old,
            )
            c.execute(
                "insert into release_journal values(?,?,?,?)",
                (revision + 1, target, verdict, json.dumps(info)),
            )
            result = {**s, **info, "revision": revision + 1, "version": target, "outcome": verdict}
            if idem:
                c.execute(
                    "insert into release_request values(?,?,?,?)", (actor, idem, fp, json.dumps(result))
                )
            return result

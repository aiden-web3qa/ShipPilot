"""Compare the previous reader in a new process while writes and claims are paused."""

import json
import os
import subprocess
import sys
from pathlib import Path


def check(dsn, tenant, actor, eids, rid):
    from uuid import uuid4

    from core.common import require
    from core.db import isolated
    from core.evidence.register import read
    from core.returns.open import read as case
    from core.uow import Context

    ctx = Context(tenant, actor, str(uuid4()))
    with isolated(dsn, tenant, "ship_api") as c:
        require(
            not c.execute("select 1 from service_gate where write_enabled or workers_enabled").fetchone(),
            409,
            "PAUSE_FIRST",
        )
        data = [read(c, ctx, {}, eid) for eid in eids]
        return dict(
            case=case(c, ctx, {}, rid)["version"],
            evidence=[
                dict(
                    eid=r["evidence_id"],
                    version=r["version"],
                    integrity=r["integrity"],
                    hash=r["manifest_sha256"],
                    receipt=r["receipt"]["body"]["receipt_id"] if r["receipt"] else None,
                )
                for r in data
            ],
            holds=c.execute("select count(*) n from hold where released_at is null").fetchone()["n"],
            active_grants=c.execute(
                "select count(*) n from access_grant where revoked_at is null and expires_at>now()"
            ).fetchone()["n"],
            jobs=c.execute("select kind,state,attempts from job order by kind,state,attempts").fetchall(),
        )


def compare(dsn, tenant, actor, eids, rid):
    from core.common import require

    args = [dsn, tenant, actor, eids, rid]
    root = Path(os.environ.get("P1_PREVIOUS_READER", Path.cwd())).resolve()
    require((root / "core/returns/open.py").is_file(), 409, "NO_READER")
    current = check(*args)
    # Reader is a trusted, previously staged build. The DSN never appears on the command line.
    run = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), str(root)],
        input=json.dumps(args),
        text=True,
        capture_output=True,
        timeout=30,
    )
    require(run.returncode == 0, 409, "INCOMPATIBLE_READ_ONLY")
    other = json.loads(run.stdout)
    require(current == other, 409, "READER_MISMATCH")
    return dict(previous_reader=root != Path.cwd().resolve(), same=True, read_only=True, **other)


if __name__ == "__main__":
    sys.path.insert(0, sys.argv[1])
    args = json.loads(sys.stdin.read())
    from psycopg.conninfo import make_conninfo

    args[0] = make_conninfo(args[0], options="-c default_transaction_read_only=on")
    print(json.dumps(check(*args)))

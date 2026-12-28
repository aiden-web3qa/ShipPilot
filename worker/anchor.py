"""Use a separately controlled signer and append-only destination in deployment."""

import hashlib
import json
import os
from base64 import b64encode

import rfc8785

from core.audit import validate_chain
from core.common import now, utc
from core.db import isolated, scope


def anchor_once(dsn, tenant, vault, private):
    vault.mkdir(parents=True, exist_ok=True)
    prefix = hashlib.sha256(tenant.encode()).hexdigest() + "-"
    with isolated(dsn, tenant, "ship_anchor") as c:
        c.execute("select pg_advisory_lock(hashtextextended(%s,0))", ("anchor:" + tenant,))
        # The session lock is released by isolated() closing its dedicated connection.
        # Do not keep a SQL transaction open while performing external I/O.
        c.commit()
        previous = sorted(vault.glob(prefix + "*.json"))
        old = json.loads(previous[-1].read_bytes()) if previous else None
        c.execute("set transaction isolation level repeatable read, read only")
        scope(c, tenant)
        head = c.execute(
            "select chain_seq from anchor where chain_id='main' order by chain_seq desc limit 1"
        ).fetchone()
        if head and (not old or old["body"]["count"] < head["chain_seq"]):
            raise ValueError("missing external anchor")
        # Read the head and rows under one snapshot. New appends wait for the next anchor.
        recorded = c.execute("select chain_seq,row_hash from chain_head where chain_id='main'").fetchone()
        rows = c.execute("select * from audit_log where chain_id='main' order by chain_seq").fetchall()
        c.commit()
        if rows and not recorded:
            raise ValueError("chain head missing")
        result = validate_chain(rows, old, private.public_key(), tenant)
        if recorded and (len(rows) != recorded["chain_seq"] or recorded["row_hash"] != result["head"]):
            raise ValueError("chain head mismatch")
        if not rows:
            return None
        keyid = hashlib.sha256(private.public_key().public_bytes_raw()).hexdigest()
        dest = vault / (prefix + f"{len(rows):020d}.json")
        if old and result["anchored"] == len(rows):
            record = old
        else:
            body = {
                "tenant": tenant,
                "chain": "main",
                "count": len(rows),
                "hash": result["head"],
                "key_id": keyid,
                "signed_at": utc(now()),
            }
            record = {"body": body, "signature_b64": b64encode(private.sign(rfc8785.dumps(body))).decode()}
            with dest.open("xb") as f:
                f.write(rfc8785.dumps(record))
                f.flush()
                os.fsync(f.fileno())
        scope(c, tenant)
        c.execute(
            """insert into anchor values(%s,'main',%s,%s,%s,clock_timestamp()) on conflict do nothing""",
            (tenant, len(rows), dest.name, keyid),
        )
        return record


def run_pending(dsns, tenant, vault, private, batch=128):
    """Coalesce requests. Publishing a second time for the same sequence is safe."""
    from uuid import uuid4

    from worker.claim import Queue

    q = Queue(dsns["worker"], tenant)
    owner = str(uuid4())
    # One claim transaction and one settlement transaction per batch. No locks during signing.
    with q.tx() as c:
        c.execute("""update job set state='FAILED',last_error='LEASE_LIMIT' where kind='ANCHOR' and attempts>=5
          and (state='WAIT' or (state='RUNNING' and lease_until<=clock_timestamp()))""")
        leases = c.execute(
            """with picked as (select job_id from job where kind='ANCHOR' and attempts<5
           and ((state='WAIT' and available_at<=clock_timestamp()) or (state='RUNNING' and lease_until<=clock_timestamp()))
           order by available_at,job_id limit %s for update skip locked)
           update job set lease_epoch=lease_epoch+1,lease_owner=%s,lease_until=clock_timestamp()+interval '90 seconds',
           state='RUNNING',attempts=attempts+1 from picked where job.job_id=picked.job_id returning job.*""",
            (batch, owner),
        ).fetchall()
    if not leases:
        return None

    def settle(success):
        with q.tx() as c:
            c.execute(
                """update job j set state=case when %s then 'DONE' when attempts>=5 then 'FAILED' else 'WAIT' end,
             finished_at=case when %s then clock_timestamp() end,last_error=case when not %s then 'ANCHOR_FAILED' end,
             available_at=clock_timestamp()+least(300,power(2,least(attempts,8)))*interval '1 second'
             from unnest(%s::uuid[],%s::bigint[]) as l(id,epoch)
             where j.job_id=l.id and j.lease_epoch=l.epoch and j.lease_owner=%s and j.state='RUNNING' and j.lease_until>clock_timestamp()""",
                (
                    success,
                    success,
                    success,
                    [r["job_id"] for r in leases],
                    [r["lease_epoch"] for r in leases],
                    owner,
                ),
            )

    try:
        result = anchor_once(dsns["anchor"], tenant, vault, private)
        if not result or any(t["input_ref"]["through"] > result["body"]["count"] for t in leases):
            raise ValueError("missing committed audit records")
    except Exception:
        settle(False)
        raise
    settle(True)
    return result

"""Append under the DB head lock. Verify against a separate signed receipt, including tail length."""

import json
from base64 import b64decode
from hashlib import sha256
from uuid import uuid4

import rfc8785
from cryptography.exceptions import InvalidSignature

from core.common import utc
from core.db import isolated


def append(c, ctx, action, resource, payload):
    p = c.execute("select * from audit_prepare()").fetchone()
    t = c.execute("select clock_timestamp() t").fetchone()["t"]
    d = dict(
        tenant_id=ctx.tenant,
        chain_id="main",
        log_id=str(p["log_no"]),
        chain_seq=str(p["seq_no"]),
        action=action,
        actor_id=ctx.actor,
        resource_id=resource,
        request_id=ctx.request_id,
        command_id=ctx.command_id or str(uuid4()),
        created_at=utc(t),
        format_version="1.1",
        payload_json=payload,
    )
    c.execute("select audit_append(%s,%s)", (rfc8785.dumps(d), p["prior"]))
    from worker.claim import Queue

    Queue.enqueue(
        c, ctx.tenant, "ANCHOR", f"main:{p['seq_no']}", {"chain_id": "main", "through": p["seq_no"]}
    )
    return p["seq_no"]


def audit_rows(dsn, tenant):
    with isolated(dsn, tenant, "ship_inspector") as c:
        return c.execute("select * from audit_log where chain_id='main' order by chain_seq").fetchall()


def validate_chain(rows, anchor, public_key, tenant):
    anchored = 0
    prev = "0" * 64
    if anchor is not None:
        body = anchor["body"]
        try:
            public_key.verify(b64decode(anchor["signature_b64"], validate=True), rfc8785.dumps(body))
        except InvalidSignature as exc:
            raise ValueError("anchor signature") from exc
        anchored = body["count"]
        if body["tenant"] != tenant or body["chain"] != "main" or anchored <= 0:
            raise ValueError("anchor scope")
        if anchored > len(rows):
            raise ValueError("truncated tail")
    for seq, row in enumerate(rows, 1):
        data = bytes(row["canonical_body"])
        v = json.loads(data)
        if (
            v.get("tenant_id") != tenant
            or row["chain_id"] != "main"
            or row["chain_seq"] != seq
            or row["prev_hash"] != prev
            or data != rfc8785.dumps(v)
        ):
            raise ValueError(f"chain sequence {seq}")
        for name in (
            "tenant_id",
            "chain_id",
            "log_id",
            "chain_seq",
            "actor_id",
            "action",
            "resource_id",
            "command_id",
            "request_id",
            "created_at",
        ):
            actual = utc(row[name]) if name == "created_at" else str(row[name])
            if v[name] != actual:
                raise ValueError(f"field {name} at {seq}")
        prev = sha256(b"agri.audit.v1" + bytes.fromhex(prev) + data).hexdigest()
        if row["row_hash"] != prev:
            raise ValueError(f"digest {seq}")
        if seq == anchored and prev != anchor["body"]["hash"]:
            raise ValueError("external anchor mismatch")
    return {"anchored": anchored, "unchecked_tail": len(rows) - anchored, "head": prev}

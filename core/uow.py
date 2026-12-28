import random
import time
from dataclasses import dataclass, field
from uuid import uuid4

from psycopg.errors import DeadlockDetected, SerializationFailure
from psycopg.types.json import Jsonb

from core import audit
from core.common import Problem, digest, validate


@dataclass
class Context:
    tenant: str
    actor: str
    request_id: str
    cert: str | None = None
    command_id: str = field(default_factory=lambda: str(uuid4()))
    expires: int | None = None


@dataclass
class Effect:
    data: dict
    action: str
    resource: str
    version: int
    event: str | None = None
    detail: dict = field(default_factory=dict)
    scope: dict = field(default_factory=dict)


def denied(db, ctx, reason):
    # Never store request headers, raw barcodes, or business payloads in the rejection record.
    with db.transaction(ctx.tenant) as c:
        audit.append(c, ctx, "ACCESS_DENIED", "access", {"reason": reason})


def command_key(ctx, operation, idem, body):
    # The two collection commands have a stable order or station target.
    if operation == "pushOrder":
        operation += "/" + digest([body["platform"], body["shop_id"], body["order_id"]])
    elif operation in ("openReturn", "applySettlement"):
        operation += "/" + digest(body["return_id"])
    elif operation == "issueShift":
        operation += "/" + digest(body["station_id"])
    if "_target" in body:
        operation += "/" + digest(body["_target"])
    fingerprint = digest({"operation": operation, "version": "1.1", "input": body})
    return (ctx.tenant, ctx.actor, operation, idem), fingerprint


def committed(c, ident, fingerprint):
    prior = c.execute(
        """select digest,result_ref,status_code from command_log
        where tenant_id=%s and actor_id=%s and operation=%s and idem_key=%s""",
        ident,
    ).fetchone()
    if prior and prior["digest"] != fingerprint:
        raise Problem(409, "IDEMPOTENCY_CONFLICT")
    return prior


def _execute(db, ctx, operation, idem, body, out_schema, status, authorize, apply, restore):
    ident, fingerprint = command_key(ctx, operation, idem, body)
    with db.transaction(ctx.tenant) as c:
        access = authorize(c, ctx, body)
        first = c.execute(
            """INSERT INTO command_log(tenant_id,actor_id,operation,idem_key,command_id,digest)
               VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING command_id""",
            (*ident, ctx.command_id, fingerprint),
        ).fetchone()
        if not first:
            prior = committed(c, ident, fingerprint)
            if not prior:
                raise Problem(503, "RETRY_COMMAND")
            return restore(c, ctx, body, access, prior["result_ref"]) if restore else prior["result_ref"]
        from ops.gates import check

        check(c, ctx, operation, body)
        change = apply(c, ctx, body, access)
        validate(out_schema, change.data)
        if change.event:
            event = uuid4()
            c.execute(
                """INSERT INTO outbox(tenant_id,event_id,event_type,resource_id,version,scope,request_id)
                         VALUES(%s,%s,%s,%s,%s,%s,%s)""",
                (
                    ctx.tenant,
                    event,
                    change.event,
                    change.resource,
                    change.version,
                    Jsonb(change.scope),
                    ctx.request_id,
                ),
            )
        audit.append(c, ctx, change.action, change.resource, change.detail)
        c.execute(
            """update command_log set status_code=%s,result_ref=%s
                     where tenant_id=%s and command_id=%s""",
            (
                status,
                Jsonb({"grant": True} if operation == "authorizePart" else change.data),
                ctx.tenant,
                ctx.command_id,
            ),
        )
        return change.data


def execute(*args, **kwargs):
    for attempt in range(3):
        try:
            return _execute(*args, **kwargs)
        except (DeadlockDetected, SerializationFailure):
            if attempt == 2:
                raise
            time.sleep(random.uniform(0.005, 0.05) * (attempt + 1))
    raise RuntimeError("retry exhausted")

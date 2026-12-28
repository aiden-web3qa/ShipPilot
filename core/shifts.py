from base64 import b64encode
from datetime import timedelta
from uuid import uuid4

import rfc8785
from psycopg.types.json import Jsonb

from core.common import require, utc
from core.uow import Effect


def issue(settings, deps, db, ctx, params, idem):
    from core.common import Problem
    from core.identity import station_auth
    from core.uow import command_key, committed

    with db.transaction(ctx.tenant) as c:
        station, until = station_auth(c, ctx, params)
        if committed(c, *command_key(ctx, "issueShift", idem, params)):
            # Return through the shared replay path, including a fresh authorization check.
            def lost_result(*args):
                raise Problem(503, "RETRY_COMMAND")

            return lost_result
    if deps.local:
        from edge.db import connect

        with connect(deps.local.path) as db_local:
            active = db_local.execute(
                "select 1 from local_session where station=? and state in ('STARTING','RECORDING','CLOSING')",
                (params["station_id"],),
            ).fetchone()
            require(not active, 409, "STATION_BUSY")
    current = deps.clock()
    end = min(current + timedelta(seconds=settings.max_offline), until)
    require(end > current, 403, "SHIFT_EXPIRED")
    ticket = str(uuid4())
    body = {
        "tenant_id": ctx.tenant,
        "warehouse_id": station["warehouse_id"],
        "station_id": station["station_id"],
        "actor_id": ctx.actor,
        "shift_ticket_id": ticket,
        "not_before": utc(current),
        "expires_at": utc(end),
        "config_sha256": station["config_sha256"],
        "allowed_actions": ["CAPTURE", "REWEIGH", "SEAL", "VIEW_SHIFT", "ABORT"],
        "key_id": settings.ticket_key_id,
    }
    try:
        signature = b64encode(deps.signer.sign(rfc8785.dumps(body))).decode()
    except (OSError, RuntimeError) as e:
        raise Problem(503, "SIGNER_UNAVAILABLE") from e

    def apply(c, ctx, params, access):
        latest, valid_until = access
        require(station == latest and end <= valid_until and deps.clock() < end, 409, "REISSUE_REQUIRED")
        c.execute(
            """insert into shift_ticket(tenant_id,ticket_id,station_id,actor_id,not_before,expires_at,body,key_id,signature_b64,boot_id)
          values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                ctx.tenant,
                ticket,
                body["station_id"],
                ctx.actor,
                body["not_before"],
                body["expires_at"],
                Jsonb(body),
                settings.ticket_key_id,
                signature,
                params["boot_id"],
            ),
        )
        return Effect(
            {"body": body, "signature_b64": signature, "server_time": utc(current)},
            "ISSUE_SHIFT",
            ticket,
            1,
            "SHIFT_ISSUED",
            {"station": body["station_id"]},
            {"warehouse": body["warehouse_id"]},
        )

    return apply


def restore(c, ctx, params, access, prior):
    rec = c.execute(
        """select 1 from shift_ticket where ticket_id=%s and revoked_at is null
      and expires_at>clock_timestamp() and actor_id=%s and station_id=%s and boot_id=%s""",
        (prior["body"]["shift_ticket_id"], ctx.actor, params["station_id"], params["boot_id"]),
    ).fetchone()
    require(rec, 409, "REISSUE_REQUIRED")
    return prior


def recheck(c, ctx, ticket, clock):
    require(ctx.cert, 403, "DEVICE_REQUIRED")
    row = c.execute(
        """select t.*,s.enabled,s.config_sha256,s.required_role,s.warehouse_id from shift_ticket t join station s using(tenant_id,station_id)
                     where ticket_id=%s and cert_ref=%s""",
        (ticket, ctx.cert),
    ).fetchone()
    require(row, 404, "NOT_VISIBLE")
    at = clock()
    revoked = row["revoked_at"]
    rights = c.execute(
        """select max(least(expires_at,coalesce(revoked_at,expires_at))) as last_allowed from role_scope
       where actor_id=%s and role_code=%s and warehouse_id=%s""",
        (row["actor_id"], row["required_role"], row["warehouse_id"]),
    ).fetchone()
    end = rights["last_allowed"] or row["not_before"]
    if end < row["expires_at"] and end <= at:
        revoked = min(revoked or end, end)
    if (
        row["warehouse_id"] != row["body"]["warehouse_id"]
        or not row["enabled"]
        or row["config_sha256"] != row["body"]["config_sha256"]
    ):
        revoked = row["not_before"]
    return {
        "shift_ticket_id": ticket,
        "status": "REVOKED" if revoked else ("EXPIRED" if at >= row["expires_at"] else "VALID"),
        "revoked_at": utc(revoked) if revoked else None,
        "not_before": utc(row["not_before"]),
        "expires_at": utc(row["expires_at"]),
        "server_time": utc(at),
    }

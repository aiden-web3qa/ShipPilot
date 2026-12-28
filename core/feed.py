"""Freeze the queue once. Publish only committed events behind one per-tenant lock."""

from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from core import cases
from core.common import Problem, digest, now, require, utc
from core.evidence.register import can_see, record
from core.identity import scopes


def publish(c, x):
    c.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))", ("feed:" + x.tenant,))
    c.execute("""with batch as (
      select event_id, row_number() over(order by created_at,event_id)+(select coalesce(max(stream_seq),0) from outbox) n
      from outbox where stream_seq is null)
      update outbox o set stream_seq=b.n,published_at=clock_timestamp() from batch b where o.event_id=b.event_id""")
    return c.execute("select coalesce(max(stream_seq),0) n from outbox").fetchone()["n"]


def read(c, x, params, events=False):
    rights = scopes(c, x, ["REVIEWER", "SUPERVISOR"])
    shops = sorted({a["shop_id"] for a in rights})
    stamp = digest(
        sorted([[a["role_code"], a["shop_id"], a["warehouse_id"], str(a["expires_at"])] for a in rights])
    )
    status = params.get("status")
    require(
        status is None
        or status in ("OPEN", "WAIT_RETURN", "IN_REVIEW", "NEED_INFO", "DECIDED", "CLOSED", "CANCELLED"),
        422,
        "INVALID_STATUS",
    )
    code = 410 if events else 409
    try:
        limit = int(params.get("limit", 30))
        require(1 <= limit <= 100, 422, "BAD_LIMIT")
        cur = params.get("cursor")
        token, offset, typ = cur.split(".") if cur else (str(uuid4()), "0", "")
        token = str(UUID(token))
        pos = int(offset)
        require(0 <= pos < 2**63, code, "STALE_CURSOR")
    except (TypeError, ValueError) as err:
        raise Problem(code, "STALE_CURSOR") from err
    c.execute("delete from feed_snapshot where expires_at<=clock_timestamp()")
    if cur:
        page = c.execute(
            "select * from feed_snapshot where snapshot_id=%s and actor_id=%s and scope_hash=%s and expires_at>clock_timestamp()",
            (token, x.actor, stamp),
        ).fetchone()
        require(page and typ == ("e" if events else "q"), code, "STALE_CURSOR")
        frozen = page["frozen_rows"]
        water = page["watermark"]
    else:
        from core.returns.open import shape

        water = publish(c, x)
        rows = (
            []
            if events
            else [
                shape(a, True)
                for a in c.execute(
                    """select * from return_case where shop_id=any(%s) and (%s::text is null or status=%s) order by deadline_at nulls first,return_id""",
                    (shops, status, status),
                )
            ]
        )
        if events:
            water = 0
        frozen = dict(items=rows, status=status, at=utc(now()))
        c.execute(
            "insert into feed_snapshot values(%s,%s,%s,%s,%s,%s,clock_timestamp()+interval '15 minutes')",
            (x.tenant, token, stamp, x.actor, water, Jsonb(frozen)),
        )
    if not events:
        rows = frozen["items"]
        require(frozen["status"] == status and (not cur or 0 < pos < len(rows)), 409, "STALE_CURSOR")
        end = pos + limit
        return dict(
            items=rows[pos:end],
            as_of=frozen["at"],
            next_cursor=f"{token}.{end}.q" if end < len(rows) else None,
            resume_cursor=f"{token}.{water}.e",
        )
    high = publish(c, x)
    require(water <= pos <= high, 410, "STALE_CURSOR")
    page = c.execute(
        """select * from outbox where stream_seq>%s and stream_seq<=%s
      and scope->>'shop_id'=any(%s) order by stream_seq limit %s""",
        (pos, high, shops, limit + 1),
    ).fetchall()
    items = [
        dict(
            event_id=str(a["event_id"]),
            type=a["event_type"],
            resource_id=a["resource_id"],
            version=a["version"],
            occurred_at=utc(a["created_at"]),
            request_id=str(a["request_id"]),
            cursor=f"{token}.{a['stream_seq']}.e",
        )
        for a in page[:limit]
    ]
    more = len(page) > limit
    tail = items[-1]["cursor"] if more else f"{token}.{high}.e"
    return dict(items=items, as_of=utc(now()), next_cursor=tail if more else None, resume_cursor=tail)


def materials(c, x, rid):
    r = cases.case(c, rid, cases.shops(c, x))
    items = []
    for m in cases.material(c, r):
        can_see(c, x, record(c, str(m["evidence_id"])))
        w = m["manifest"]["weight"]
        refs = {
            str(a["asset_id"]): a
            for a in c.execute("select * from asset where evidence_id=%s", (m["evidence_id"],))
        }
        assets = []
        for a in m["manifest"]["assets"]:
            row = refs[a["asset_id"]]
            assets.append(
                dict(
                    asset_id=a["asset_id"],
                    asset_version=row["version_id"],
                    role=a["role"],
                    captured_at=a["captured_at"],
                    available=bool(row["verified_at"] and m["integrity"] == "VERIFIED"),
                )
            )
        items.append(
            dict(
                evidence_id=str(m["evidence_id"]),
                mapping_version=m["mapping_version"],
                completeness=m["completeness"],
                assets=assets,
                missing=m["missing_items"],
                gross_g=w["gross_weight_g"],
                net_g=w["net_weight_g"],
                **{k: w[k] for k in ("weight_version", "packaging_g", "ice_g", "other_tare_g")},
            )
        )
    pending = [
        dict(
            task_id=str(a["task_id"]),
            return_id=rid,
            local_ticket_id=a["local_ticket_id"],
            due_at=utc(a["due_at"]),
            owner_id=a["owner_id"],
            state=a["state"],
            version=a["version"],
        )
        for a in c.execute(
            "select * from assignment where state='OPEN' and return_id=%s order by due_at,task_id", (rid,)
        )
    ]
    facts = [
        str(f["fact_id"])
        for f in c.execute(
            "select fact_id from case_fact where return_id=%s and valid order by fact_id", (rid,)
        )
    ]
    return dict(
        return_id=rid,
        case_version=r["version"],
        expected_tracking_masked=[
            "***" + v[-min(4, len(v) // 2) :] if len(v) > 1 else "***" for v in r["expected_tracking"]
        ],
        items=items,
        pending=pending,
        active_fact_ids=facts,
    )

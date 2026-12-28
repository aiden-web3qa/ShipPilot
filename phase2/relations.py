"""Read-only advice from synthetic fulfillment facts. No effect on the phase-one score.

Caller authorizes the case and the shop and audits the acting account. All SQL
uses an app-tenant-scoped transaction. Only DEMO fixture values enter the loader.
"""

import math
from datetime import UTC, datetime, timedelta
from time import perf_counter

from psycopg.errors import LockNotAvailable, QueryCanceled
from psycopg.types.json import Jsonb

from core.common import Problem, digest, require, utc
from phase2.relations_logic import STATION, display_id, normalize, summarize, token

# Per-field, per-origin allowlist for the synthetic lab only. No default approval for device/IP.
ACL = {("address", "form", "REVIEW"), ("address", "station", "REVIEW"), ("phone", "form", "REVIEW")}
DEMO_INPUTS = {
    1: ("address", "form", "模拟市测试区演练路8号3栋2单元601室"),
    2: ("phone", "form", "13600000001"),
    3: ("address", "station", STATION),
    4: ("device", "device", "SIM-TABLET"),
    5: ("ip", "device", "192.0.2.1"),
    6: ("phone", "form", "136****0001"),
    7: ("address", "form", "3-2"),
}
WINDOW = timedelta(hours=168)
MAX_ROWS = 96
FILTER = "tenant_id=%s and shop_id=%s and dataset=%s"
SELECT_SCOPE = "select * from p2_rel_scope where " + FILTER


def admitted(kind, source, value):
    if (kind, source, "REVIEW") not in ACL:
        return None
    return normalize(kind, value)


def _alias(c, scope, slot, key_id):
    kind, origin, value = DEMO_INPUTS[slot]
    canonical = admitted(kind, origin, value)
    require(canonical is not None, 403, "FIELD_DISABLED")
    mac = token(scope[0], scope[1], kind, canonical, key_id)
    c.execute("insert into p2_rel_alias values(%s,%s,%s,%s,%s,%s)", (*scope, slot, key_id, mac))


def _fixture(c, scope):
    """Import synthetic field observations once; simultaneous readers share the unique scope."""
    require(
        c.execute("select current_setting('app.tenant_id',true) as tenant").fetchone()["tenant"]
        == scope[0],
        404,
        "NOT_VISIBLE",
    )
    if c.execute(SELECT_SCOPE, scope).fetchone():
        return
    created = c.execute(
        """insert into p2_rel_scope(tenant_id,shop_id,dataset) values(%s,%s,%s)
                      on conflict do nothing returning loaded_at""",
        scope,
    ).fetchone()
    if not created:
        return
    for slot, (kind, origin, raw) in DEMO_INPUTS.items():
        if admitted(kind, origin, raw) is None:
            continue
        confidence = "PUBLIC" if origin == "station" else "VERIFIED"
        c.execute(
            "insert into p2_rel_node values(%s,%s,%s,%s,%s,%s,'REVIEW','SIM-N1',%s)",
            (*scope, slot, kind, origin, confidence),
        )
        _alias(c, scope, slot, 1)
    c.execute(
        """insert into p2_rel_event
        select %s,%s,%s,seq,slot,actor,ord,kind,stamp,stamp,null,'SIM-other'
        from (values (1,0,10,'signed',6),(2,0,10,'claim',4),(3,1,11,'signed',5),
                     (4,1,11,'claim',3),(5,1,11,'claim',2),(6,1,12,'signed',2)) as x(seq,actor,ord,kind,age)
        cross join (values(1),(2)) n(slot)
        cross join lateral (select %s::timestamptz-age*interval '24 hours' as stamp) t""",
        (*scope, created["loaded_at"]),
    )
    # The public collection point has many accounts. Only the target edge should be materialized.
    c.execute(
        """insert into p2_rel_event select %s,%s,%s,100+n,3,n,100+n,'signed',%s::timestamptz-interval '1 day',
               %s::timestamptz-interval '1 day',null,'SIM-other'
               from generate_series(0,599) n""",
        (*scope, created["loaded_at"], created["loaded_at"]),
    )


def _nodes(c, scope, at):
    # Matching either active key must not multiply observations. The slot is the protected alias key.
    return c.execute(
        """select n.slot,n.kind,n.source_group,(n.confidence='PUBLIC' or exists(
        select 1 from p2_rel_change x where (x.tenant_id,x.shop_id,x.dataset,x.slot)=(n.tenant_id,n.shop_id,n.dataset,n.slot)
          and x.at<%s and x.action='PUBLIC')) as shared
        from p2_rel_node n where (n.tenant_id,n.shop_id,n.dataset)=(%s,%s,%s)
        and n.purpose='REVIEW' and n.rule_version='SIM-N1'
        and exists(select 1 from p2_rel_alias a where (a.tenant_id,a.shop_id,a.dataset,a.slot)=(n.tenant_id,n.shop_id,n.dataset,n.slot))
        and not exists(select 1 from p2_rel_change x where (x.tenant_id,x.shop_id,x.dataset,x.slot)=(n.tenant_id,n.shop_id,n.dataset,n.slot)
          and x.at<%s and x.action='WRONG')
        order by n.slot limit 500""",
        (at, *scope, at),
    ).fetchall()


def _load(c, scope, start, at, bounded):
    found = []
    for node in _nodes(c, scope, at):
        if (node["kind"], node["source_group"], "REVIEW") not in ACL:
            continue
        bounded()
        args = (*scope, node["slot"], start, at, at, at, scope[2], MAX_ROWS + 1)

        def fetch(only_target, params=args):
            return c.execute(
                """select account_key,order_key,happened_at,event_kind from p2_rel_event where """
                + FILTER
                + """ and slot=%s and happened_at>=%s and happened_at<%s and visible_at<%s
                and (invalidated_at is null or invalidated_at>=%s) and source_case<>%s """
                + (" and account_key=0" if only_target else "")
                + " order by happened_at desc,event_id limit %s",
                params,
            ).fetchall()

        shared = node["shared"]
        rows = fetch(shared)
        if len(rows) > MAX_ROWS:
            shared = True
            bounded()
            rows = fetch(True)[:MAX_ROWS]
        found.append((node["slot"], node["kind"], node["source_group"], shared, rows))
    return found


def query(c, tenant, shop, rid, *, as_of=None, budget_ms=200, node_limit=500, edge_limit=2000):
    scope = (tenant, shop, rid)
    require(
        isinstance(node_limit, int)
        and 1 <= node_limit <= 500
        and isinstance(edge_limit, int)
        and 1 <= edge_limit <= 2000
        and isinstance(budget_ms, (float, int))
        and 0 <= budget_ms <= 200,
        422,
        "GRAPH_BUDGET",
    )
    require(as_of is None or (isinstance(as_of, datetime) and as_of.tzinfo is not None), 422, "GRAPH_AS_OF")
    t0 = perf_counter()

    def elapsed():
        return (perf_counter() - t0) * 1000

    def expired():
        return elapsed() >= budget_ms

    def bounded():
        remaining = budget_ms - elapsed()
        if remaining <= 0:
            raise TimeoutError
        c.execute("select set_config('statement_timeout',%s,true)", (str(math.ceil(remaining)) + "ms",))

    at = as_of.astimezone(UTC) if as_of else datetime.now(UTC)
    limits = (node_limit, edge_limit)
    metadata = []
    generation = 0
    captured = at
    batch = False
    try:
        with c.transaction():
            prior = c.execute("show statement_timeout").fetchone()["statement_timeout"]
            bounded()
            _fixture(c, scope)
            bounded()
            state = c.execute(SELECT_SCOPE + " for share", scope).fetchone()
            generation = state["generation"]
            captured = state["created_at"]
            if as_of is None:
                at = c.execute("select clock_timestamp() as t").fetchone()["t"]
            bounded()
            changes = c.execute(
                "select at,action from p2_rel_change where "
                + FILTER
                + " and at<%s order by generation desc limit 12",
                (*scope, at),
            ).fetchall()
            metadata = [dict(action=x["action"], at=utc(x["at"])) for x in reversed(changes)]
            if changes:
                captured = changes[0]["at"]
            bounded()
            batch = c.execute(
                "select exists(select 1 from p2_rel_change where "
                + FILTER
                + " and action='BATCH' and at<%s) as flagged",
                (*scope, at),
            ).fetchone()["flagged"]
            rows = _load(c, scope, at - WINDOW, at, bounded)
            c.execute("select set_config('statement_timeout',%s,true)", (prior,))
            result = summarize(
                scope, generation, rows, captured, at, metadata, limits, expired, batch=batch
            )
    except (TimeoutError, QueryCanceled, LockNotAvailable):
        result = summarize(
            scope, generation, [], captured, at, metadata, limits, expired, "TIMEOUT", batch=batch
        )
    result.update(
        window_start=(at - WINDOW).isoformat(timespec="microseconds").replace("+00:00", "Z"),
        elapsed_ms=round(elapsed(), 3),
    )
    return result


def _lock(c, scope):
    _fixture(c, scope)
    return c.execute(SELECT_SCOPE + " for update", scope).fetchone()


def _advance(c, scope, slot, action, reason, at=None):
    row = c.execute(
        "update p2_rel_scope set generation=generation+1,loaded_at=coalesce(%s,clock_timestamp()) where "
        + FILTER
        + " returning generation,loaded_at",
        (at, *scope),
    ).fetchone()
    c.execute(
        """insert into p2_rel_change (tenant_id,shop_id,dataset,generation,slot,action,reason_hash,at)
        values(%s,%s,%s,%s,%s,%s,%s,%s)""",
        (*scope, row["generation"], slot, action, digest([action, reason]), row["loaded_at"]),
    )
    c.execute("delete from p2_rel_checkpoint where " + FILTER, scope)


def correct(c, tenant, shop, rid, node_id, action, reason):
    scope = (tenant, shop, rid)
    require(
        isinstance(reason, str)
        and 0 < len(reason.strip()) <= 240
        and action in ("PUBLIC", "WRONG", "BATCH"),
        422,
        "CORRECTION",
    )
    row = _lock(c, scope)
    at = c.execute("select clock_timestamp() as t").fetchone()["t"]
    n = next(
        (n for n in _nodes(c, scope, at) if display_id(scope, n["slot"], row["generation"]) == node_id),
        None,
    )
    if n is None:
        raise Problem(409, "STALE_NODE")
    require(not (n["shared"] and action == "PUBLIC"), 409, "ALREADY_PUBLIC")
    _advance(c, scope, n["slot"], action, reason.strip())
    return query(c, *scope)


def withdraw(c, tenant, shop, rid, kind):
    scope = (tenant, shop, rid)
    _lock(c, scope)
    require(kind in ("address", "phone", "device", "ip"), 422, "FIELD")
    # Hard removal supersedes historical read permission. Aliases and supporting edges cascade.
    count = c.execute("delete from p2_rel_node where " + FILTER + " and kind=%s", (*scope, kind)).rowcount
    if count:
        _advance(c, scope, 0, "WITHDRAW", kind)
    return query(c, *scope)


def rotate(c, tenant, shop, rid):
    scope = (tenant, shop, rid)
    row = _lock(c, scope)
    kid = row["key_id"] + 1
    for x in c.execute("select slot from p2_rel_node where " + FILTER, scope).fetchall():
        _alias(c, scope, x["slot"], kid)
    c.execute("update p2_rel_scope set key_id=%s where " + FILTER, (kid, *scope))
    _advance(c, scope, 0, "ROTATE", kid)
    return query(c, *scope)


def retire(c, tenant, shop, rid):
    scope = (tenant, shop, rid)
    state = _lock(c, scope)
    c.execute("delete from p2_rel_alias where " + FILTER + " and key_id<>%s", (*scope, state["key_id"]))
    _advance(c, scope, 0, "RETIRE", state["key_id"])
    return query(c, *scope)


def observe(
    c,
    tenant,
    shop,
    rid,
    *,
    event_id,
    account,
    order,
    event_kind,
    happened_at,
    kind,
    source,
    value,
    source_case,
):
    """Attach an approved synthetic event to an existing case alias, without storing its raw input."""
    require(
        all(type(n) is int and 0 <= n <= 2**53 - 1 for n in (event_id, account, order))
        and event_kind in ("signed", "claim")
        and isinstance(happened_at, datetime)
        and happened_at.tzinfo is not None
        and isinstance(source_case, str)
        and 0 < len(source_case.strip()) <= 160
        and isinstance(kind, str)
        and isinstance(source, str),
        422,
        "EVENT_FIELDS",
    )
    canonical = admitted(kind, source, value)
    if canonical is None or source_case.strip() == rid:
        return False

    scope = (tenant, shop, rid)
    state = _lock(c, scope)
    mac = token(tenant, shop, kind, canonical, state["key_id"])
    # Rotation writes an alias for every retained slot. Lookup by the current key avoids double use.
    node = c.execute(
        """select slot from p2_rel_alias join p2_rel_node using(tenant_id,shop_id,dataset,slot)
        where """
        + FILTER
        + """ and key_id=%s and mac=%s and kind=%s and source_group=%s
        and purpose='REVIEW' and rule_version='SIM-N1'""",
        (*scope, state["key_id"], mac, kind, source),
    ).fetchone()
    if not node:
        return False

    slot = node["slot"]
    if c.execute(
        "select 1 from p2_rel_cancellation where " + FILTER + " and event_id=%s", (*scope, event_id)
    ).fetchone():
        return False
    if c.execute(
        "select 1 from p2_rel_change where " + FILTER + " and slot=%s and action='WRONG'", (*scope, slot)
    ).fetchone():
        return False
    facts = (account, order, event_kind, happened_at.astimezone(UTC), source_case.strip())
    for old in c.execute(
        "select * from p2_rel_event where " + FILTER + " and event_id=%s", (*scope, event_id)
    ).fetchall():
        require(
            tuple(old[k] for k in ("account_key", "order_key", "event_kind", "happened_at", "source_case"))
            == facts,
            409,
            "EVENT_REUSED",
        )
        if old["slot"] == slot or old["invalidated_at"] is not None:
            return False
    visible = c.execute("select clock_timestamp() as t").fetchone()["t"]
    require(facts[3] <= visible, 422, "FUTURE_EVENT")
    c.execute(
        """insert into p2_rel_event (tenant_id,shop_id,dataset,event_id,slot,account_key,order_key,event_kind,
        happened_at,visible_at,source_case) values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (*scope, event_id, slot, *facts[:4], visible, facts[4]),
    )
    _advance(c, scope, slot, "REFRESH", event_id, visible)
    return True


def cancel(c, tenant, shop, rid, event_id):
    scope = (tenant, shop, rid)
    _lock(c, scope)
    require(type(event_id) is int and 0 <= event_id <= 2**53 - 1, 422, "EVENT_FIELDS")
    removed = c.execute(
        """insert into p2_rel_cancellation (tenant_id,shop_id,dataset,event_id) values(%s,%s,%s,%s)
        on conflict do nothing returning invalidated_at""",
        (*scope, event_id),
    ).fetchone()
    if removed:
        at = removed["invalidated_at"]
        c.execute(
            "update p2_rel_event set invalidated_at=%s where "
            + FILTER
            + " and event_id=%s and invalidated_at is null",
            (at, *scope, event_id),
        )
        _advance(c, scope, 0, "CANCEL", event_id, at)
    return query(c, *scope)


def nightly(c, tenant, shop, rid):
    scope = (tenant, shop, rid)
    _lock(c, scope)
    res = query(c, *scope)
    if not res["truncated"]:
        c.execute(
            """insert into p2_rel_checkpoint values (%s,%s,%s,%s,%s,%s)
         on conflict (tenant_id,shop_id,dataset) do update set generation=excluded.generation,
         counters=excluded.counters,as_of=excluded.as_of""",
            (*scope, res["generation"], res["as_of"], Jsonb(res["metrics"])),
        )
    return res

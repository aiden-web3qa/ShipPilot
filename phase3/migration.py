"""The read pilot is per case, supervised and bounded. The original fact table remains authoritative."""

from datetime import datetime
from time import perf_counter

import psycopg
from fastapi import Request
from psycopg.types.json import Jsonb

from core import audit, cases
from core.common import digest, require
from phase2 import relations as base
from phase2.relations_logic import summarize
from phase3.access import scope
from phase3.upgrade import Update

F = base.FILTER
API = "/v3/migration"
ROLES = ("SUPERVISOR",)


class ProjectionUnavailable(Exception):
    pass


class GraphProvider:
    @staticmethod
    def sync(c, keys, generation, position):
        if position == generation:
            return
        require(position < generation, 409, "CURSOR_AHEAD")
        changes = c.execute(
            "select generation from p2_rel_change where " + F + " and generation>%s order by generation",
            (*keys, position),
        ).fetchall()
        if position:
            require(
                [r["generation"] for r in changes] == list(range(position + 1, generation + 1)),
                409,
                "EVENT_GAP",
            )
        # Copy only missing and invalidated facts. Delete propagation uses the composite FK.
        c.execute(
            """insert into p3_projection select * from p2_rel_event where """
            + F
            + """
        on conflict(tenant_id,shop_id,dataset,event_id,slot) do update set invalidated_at=excluded.invalidated_at
        where p3_projection.invalidated_at is distinct from excluded.invalidated_at""",
            keys,
        )
        c.execute("update p3_cursor set generation=%s where " + F, (generation, *keys))

    @staticmethod
    def read(c, keys, at, before, limit, edge_limit, expired):
        # Same normalization/authorization and presentation, independently queried event projection.
        groups = []
        for field in base._nodes(c, keys, at):
            slot, k, origin, shared = (field[n] for n in ("slot", "kind", "source_group", "shared"))
            if (k, origin, "REVIEW") not in base.ACL:
                continue
            if expired():
                raise TimeoutError
            rows = c.execute(
                """select account_key,order_key,happened_at,event_kind from p3_projection
              where """
                + F
                + """ and slot=%s and source_case<>%s and happened_at>=%s and happened_at<%s
              and visible_at<%s and (invalidated_at is null or invalidated_at>=%s)
              and (account_key=0 or not %s) order by happened_at desc,event_id limit %s""",
                (*keys, slot, keys[2], at - base.WINDOW, at, at, at, shared, base.MAX_ROWS + 1),
            ).fetchall()
            if len(rows) > base.MAX_ROWS:
                raise TimeoutError
            groups.append((slot, k, origin, shared, rows))
        candidate = summarize(
            keys,
            before["generation"],
            groups,
            at,
            at,
            before["history"],
            (limit, edge_limit),
            expired,
            batch="已登记" in before["batch"],
        )
        candidate.update(age_s=before["age_s"], window_start=before["window_start"])
        return candidate

    @staticmethod
    def stop(c, keys, revision):
        # Rollback must also work when either graph reader is unavailable.
        row = c.execute(
            "update p3_cursor set enabled=false,revision=revision+1 where "
            + F
            + " and revision=%s returning generation,revision",
            (*keys, revision),
        ).fetchone()
        require(row is not None, 409, "STALE_PILOT")
        return dict(
            selected="networkx",
            revision=row["revision"],
            cursor=row["generation"],
            equal=False,
            reason=None,
            stopped=True,
        )

    def compare(
        self,
        c,
        tenant,
        shop,
        rid,
        *,
        cutoff=None,
        hops=2,
        node_limit=500,
        edge_limit=2000,
        budget_ms=200,
        catchup=True,
        force_diff=False,
        enable=None,
        revision=None,
        online=False,
    ):
        start = perf_counter()
        keys = (tenant, shop, rid)
        require(hops == 2 and tenant == "DEMO" and shop == "SHOP-A", 422, "BAD_PROJECTION")
        if enable is False:
            return self.stop(c, keys, revision)
        before = base.query(
            c, *keys, as_of=cutoff, node_limit=node_limit, edge_limit=edge_limit, budget_ms=budget_ms
        )
        generation = before["generation"]
        at = datetime.fromisoformat(before["as_of"])

        def elapsed():
            return 1000 * (perf_counter() - start)

        def expired():
            return elapsed() >= budget_ms

        pos = rev = 0
        active = False
        reason = None
        candidate = None
        try:
            with c.transaction():
                if before["truncated"] or expired():
                    raise TimeoutError
                prev = c.execute("show statement_timeout").fetchone()["statement_timeout"]
                c.execute(
                    "select set_config('statement_timeout',%s,true)",
                    (str(max(1, int(budget_ms - elapsed()))) + "ms",),
                )
                c.execute(
                    "insert into p3_cursor(tenant_id,shop_id,dataset,generation) values(%s,%s,%s,0) on conflict do nothing",
                    keys,
                )
                state = c.execute("select * from p3_cursor where " + F + " for update", keys).fetchone()
                rev, pos, active = state["revision"], state["generation"], state["enabled"]
                if enable is not None:
                    require(revision == rev, 409, "STALE_PILOT")
                if catchup:
                    self.sync(c, keys, generation, pos)
                    pos = generation
                if pos != generation:
                    reason = "LAG"
                else:
                    try:
                        candidate = self.read(c, keys, at, before, node_limit, edge_limit, expired)
                    except (RuntimeError, ValueError, LookupError, TypeError, OSError) as exc:
                        if isinstance(exc, TimeoutError):
                            raise
                        raise ProjectionUnavailable from exc
                    compare_keys = ("metrics", "nodes", "edges", "truncated", "reason", "g01", "generation")
                    if force_diff or any(candidate[k] != before[k] for k in compare_keys):
                        reason = "DIFFERENCE"
                    if expired():
                        reason = "TIMEOUT"
                if enable is True:
                    require(reason is None, 409, "NO_PARITY")
                if enable is not None or (active and reason):
                    active = enable is True and reason is None
                    rev += 1
                    c.execute(
                        "update p3_cursor set enabled=%s,revision=%s where " + F, (active, rev, *keys)
                    )
                c.execute("select set_config('statement_timeout',%s,true)", (prev,))
        except (psycopg.Error, TimeoutError, ProjectionUnavailable) as exc:
            reason = (
                "TIMEOUT"
                if isinstance(exc, (TimeoutError, psycopg.errors.QueryCanceled))
                else "PROVIDER_OFFLINE"
            )
            if enable is not None:
                require(False, 409, "PILOT_UNAVAILABLE")
            if active:
                # The failed savepoint was rolled back. Disable only the revision we just checked.
                with c.transaction():
                    changed = c.execute(
                        "update p3_cursor set enabled=false,revision=revision+1 where "
                        + F
                        + " and enabled and revision=%s returning revision",
                        (*keys, rev),
                    ).fetchone()
                    if changed:
                        rev = changed["revision"]
        selected = "projection" if active and not reason and candidate else "networkx"
        if online:
            result = candidate if selected == "projection" and candidate is not None else before
            value = dict(result, provider=selected, elapsed_ms=round(elapsed(), 3))
            if getattr(self, "monitor", False) and reason in ("TIMEOUT", "PROVIDER_OFFLINE", "DIFFERENCE"):
                value["_projection_failed"] = True
            return value
        return dict(
            generation=generation,
            cursor=pos,
            revision=rev,
            selected=selected,
            reason=reason,
            cutoff=before["as_of"],
            truncated=before["truncated"],
            equal=candidate is not None and reason is None,
            baseline=before["metrics"],
            candidate=candidate["metrics"] if candidate else None,
            node_count=len(before["nodes"]),
            edge_count=len(before["edges"]),
            elapsed_ms=round(elapsed(), 3),
        )

    def query(self, c, tenant, shop, rid):
        if tenant != "DEMO" or shop != "SHOP-A":
            return base.query(c, tenant, shop, rid)
        try:
            with c.transaction():
                cfg = c.execute("select enabled from p3_cursor where " + F, (tenant, shop, rid)).fetchone()
                if cfg and cfg["enabled"]:
                    return self.compare(c, tenant, shop, rid, online=True, catchup=False)
        except psycopg.Error:
            if getattr(self, "monitor", False):
                raise
        return dict(base.query(c, tenant, shop, rid), provider="networkx")


def install(env):
    env.graph_provider = GraphProvider()
    env.upgrade = Update(env)

    @env.app.get(API)
    def current(request: Request):
        with scope(env, request, ROLES):
            return env.upgrade.status()

    @env.app.post(API)
    def action(request: Request, body: dict):
        with scope(env, request, ROLES, write=True) as (c, x, idem):
            op = body.get("action", "")
            rev = body.get("revision")
            rid = body.get("rid")
            require(type(rev) is int and rev >= 0 and isinstance(op, str), 422, "FIELDS")
            allowed = ("TRY", "FAIL", "ROLLBACK", "COMPARE", "CANARY", "ROLLBACK_GRAPH")
            require(op in allowed, 422, "BAD_OPERATION")
            fp = digest(body)
            c.execute(
                "select pg_advisory_xact_lock(hashtextextended(%s,0))", ("p3-rollout" + x.actor + idem,)
            )
            past = c.execute(
                "select body_hash,response from p3_rollout where actor_id=%s and idem=%s", (x.actor, idem)
            ).fetchone()
            if past:
                require(past["body_hash"] == fp, 409, "IDEMPOTENCY_REUSE")
                return past["response"]
            if op in allowed[:3]:
                out = dict(station=env.upgrade.execute(op, rev, actor=x.actor, idem=idem))
            else:
                require(isinstance(rid, str) and 0 < len(rid) <= 128, 422, "NEED_CASE")
                cases.case(c, rid, ["SHOP-A"], False)
                from pilot.fault_runtime import blocked

                require(
                    (env.assist.enabled and not blocked(env, "graph")) or op == "ROLLBACK_GRAPH",
                    409,
                    "ANALYSIS_OFFLINE",
                )
                result = env.graph_provider.compare(
                    c,
                    x.tenant,
                    "SHOP-A",
                    rid,
                    revision=rev,
                    enable={"COMPARE": None, "CANARY": True, "ROLLBACK_GRAPH": False}[op],
                )
                out = dict(graph=result)
            c.execute(
                "insert into p3_rollout(tenant_id,shop_id,actor_id,idem,body_hash,response) values(%s,'SHOP-A',%s,%s,%s,%s)",
                (x.tenant, x.actor, idem, fp, Jsonb(out)),
            )
            audit.append(c, x, "P3_MIGRATION", idem, dict(action=op, revision=rev))
            return out

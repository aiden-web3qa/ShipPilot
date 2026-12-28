"""Evaluation-only lane, joined to immutable first-stage rule results by id and digest."""

import secrets
from datetime import UTC
from uuid import uuid4

import psycopg
from fastapi import Request
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from core.common import digest, require
from core.db import isolated
from core.evidence.register import uuid_text
from phase3 import shadow_metrics as metrics
from phase3 import shadow_model as model
from phase3.access import scope

API = "/v3/shadow"
ROLES = ("EVALUATOR",)
SHOP = "SHOP-A"
TENANT = "DEMO"


def private(env):
    return isolated(env.dsns["shadow"], TENANT, "ship_shadow")


def event(c, actor, action, resource):
    c.execute(
        "insert into p3_shadow_event(tenant_id,shop_id,topic,resource_id,actor,action) values(%s,%s,'EVALUATION_ONLY',%s,%s,%s)",
        (TENANT, SHOP, str(resource), actor, action),
    )


def state(c, lock=False):
    row = c.execute(
        "select revision,mode,plan_sha from p3_shadow_gate where shop_id=%s"
        + (" for update" if lock else ""),
        (SHOP,),
    ).fetchone()
    require(row and row["plan_sha"] == metrics.PLAN_SHA, 409, "PLAN_CHANGED")
    return row


def labels(c, eval_id, at):
    row = c.execute(
        """select revision,label,platform,reason,reference,actor,effective_at
      from p3_shadow_label where eval_id=%s and effective_at<=%s order by revision desc limit 1""",
        (eval_id, at),
    ).fetchone()
    if row:
        row["effective_at"] = row["effective_at"].astimezone(UTC).isoformat(timespec="microseconds")
    return row


def source(c, seen):
    return c.execute(
        """select e.* from evaluation e join return_case r using(tenant_id,return_id)
       join service_gate g using(tenant_id,shop_id)
       where r.shop_id=%s and g.workers_enabled and g.read_enabled and g.write_enabled
       and e.result->>'is_shadow_mode'='false' and not (e.eval_id=any(%s::uuid[]))
       order by e.created_at,e.eval_id limit 12""",
        (SHOP, seen),
    ).fetchall()


def capture(env):
    from pilot.fault_runtime import blocked, signal

    if blocked(env, "model"):
        return 0
    # The first-stage connection is released before fitting, scoring or writing anything.
    with private(env) as c:
        old = state(c)
        seen = [str(r["origin_id"]) for r in c.execute("select origin_id from p3_shadow_pair")]
    with env.app.state.db.transaction(TENANT) as src:
        incoming = source(src, seen)
    if not incoming:
        return 0
    prepared = []
    for row in incoming:
        s = row["input_snapshot"]
        formal = row["result"]
        sha = digest({k: v for k, v in s.items() if k != "cutoff_at"})
        if (
            formal["input_sha256"] != sha
            or sha != row["input_sha256"]
            or formal["cutoff_at"] != s["cutoff_at"]
            or formal["stage"] != s["stage"]
        ):
            prediction = dict(fallback="INVALID_SNAPSHOT")
        elif old["mode"] == "RULE":
            prediction = dict(fallback="DISABLED")
        else:
            # Apply the first-stage blocking and wait constraints to the simulated recommendation.
            prediction = model.predict(
                dict(s, can_wait=s["stage"] == "APPLICATION" and s["scope"] != "REFUND_ONLY")
            )
            if prediction.get("fallback") == "MODEL_UNAVAILABLE" and hasattr(env, "fault_signal"):
                signal(env, "model")
                return 0
        prepared.append((row, prediction))
    with env.app.state.db.transaction(TENANT) as src:
        if not src.execute(
            "select 1 from service_gate where shop_id=%s and workers_enabled and read_enabled and write_enabled",
            (SHOP,),
        ).fetchone():
            return 0
    total = 0
    with private(env) as c:
        current = state(c, True)
        if current != old:
            return 0
        for row, pred in prepared:
            formal = row["result"]
            sid = str(uuid4())
            production = dict(eval_id=str(row["eval_id"]), score=row["score"], decision=row["decision"])
            data = dict(
                case=row["return_id"],
                stage=row["stage"],
                eval_id=sid,
                production=production,
                cutoff_at=formal["cutoff_at"],
                input_sha256=row["input_sha256"],
                is_shadow_mode=True,
                feature_version=model.FEATURE_VERSION,
                prediction=pred,
                profile=current["revision"],
            )
            inserted = c.execute(
                """insert into p3_shadow_pair(tenant_id,shop_id,eval_id,origin_id,return_id,stage,cutoff,input_sha,profile_id,model_digest,payload)
                  values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict do nothing returning eval_id""",
                (
                    TENANT,
                    SHOP,
                    sid,
                    row["eval_id"],
                    row["return_id"],
                    row["stage"],
                    row["created_at"],
                    row["input_sha256"],
                    current["revision"],
                    pred.get("model"),
                    Jsonb(data),
                ),
            ).fetchone()
            if inserted:
                total += 1
                event(c, "offline-evaluator", pred.get("fallback") or "SCORED", sid)
    return total


def command(c, x, idem, action, body, fn):
    c.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))", ("shadow:" + x.actor + idem,))
    signature = digest([action, body])
    prev = c.execute(
        "select body_sha,reply from p3_shadow_command where actor=%s and idem=%s", (x.actor, idem)
    ).fetchone()
    if prev:
        require(prev["body_sha"] == signature, 409, "IDEMPOTENCY_REUSE")
        return prev["reply"]
    response = fn()
    c.execute(
        "insert into p3_shadow_command values(%s,%s,%s,%s,%s,%s)",
        (TENANT, SHOP, x.actor, idem, signature, Jsonb(response)),
    )
    return response


def record_label(c, x, b):
    require(
        set(b) == {"eval_id", "previous", "label", "reason", "reference", "platform"}, 422, "LABEL_FIELDS"
    )
    sid = uuid_text(str(b["eval_id"]))
    require(c.execute("select 1 from p3_shadow_pair where eval_id=%s", (sid,)).fetchone(), 404, "PAIR")
    c.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))", ("label:" + sid,))
    old = c.execute(
        "select coalesce(max(revision),0) n from p3_shadow_label where eval_id=%s", (sid,)
    ).fetchone()["n"]
    require(type(b["previous"]) is int and b["previous"] == old, 409, "LABEL_REVISION")
    label = b["label"]
    ref = b["reference"]
    require(
        isinstance(ref, str) and len(ref) <= 64 and all(ch.isalnum() or ch in "-_" for ch in ref),
        422,
        "REFERENCE",
    )
    require(b["platform"] in ("REFUND_GRANTED", "DENIED", "PENDING"), 422, "PLATFORM")
    if label is None:
        require(
            b["reason"] in ("APPEAL_OPEN", "IMMATURE", "CONFLICT", "INCONCLUSIVE", "REVOKED"),
            422,
            "UNRESOLVED_REASON",
        )
    else:
        require(
            isinstance(label, str)
            and label in metrics.POS | metrics.NEG
            and b["reason"] == "CONFIRMED"
            and ref.startswith("QC-")
            and len(ref) > 3,
            422,
            "INDEPENDENT_REFERENCE",
        )
    at = c.execute(
        """insert into p3_shadow_label(tenant_id,shop_id,eval_id,revision,label,platform,reason,reference,actor)
      values(%s,%s,%s,%s,%s,%s,%s,%s,%s) returning effective_at""",
        (TENANT, SHOP, sid, old + 1, label, b["platform"], b["reason"], ref, x.actor),
    ).fetchone()["effective_at"]
    event(c, x.actor, "LABEL_" + b["reason"], sid)
    return labels(c, sid, at)


def control(c, x, b):
    old = state(c, True)
    require(type(b.get("revision")) is int and old["revision"] == b["revision"], 409, "PROFILE_CHANGED")
    require(b.get("action") in ("SHADOW", "STOP", "ADVANCE"), 422, "ACTION")
    require(b["action"] != "ADVANCE", 409, "SYNTHETIC_HOLD")
    mode = "SHADOW" if b["action"] == "SHADOW" else "RULE"
    require(old["mode"] != mode, 409, "UNCHANGED")
    c.execute("update p3_shadow_gate set revision=revision+1,mode=%s where shop_id=%s", (mode, SHOP))
    event(c, x.actor, mode, old["revision"] + 1)
    return state(c)


def install(env):
    pw = secrets.token_hex(24)
    with psycopg.connect(env.owner) as c:
        if (
            getattr(env, "persistent", False)
            and c.execute("select 1 from pg_roles where rolname='lab_shadow'").fetchone()
        ):
            c.execute(sql.SQL("alter role lab_shadow login password {}").format(sql.Literal(pw)))
        else:
            c.execute(
                sql.SQL("create role lab_shadow login password {} in role ship_shadow").format(
                    sql.Literal(pw)
                )
            )
        c.execute(
            "insert into ship_p1.p3_shadow_gate values(%s,%s,1,'SHADOW',%s) on conflict do nothing",
            (TENANT, SHOP, metrics.PLAN_SHA),
        )
    env.dsns["shadow"] = make_conninfo(env.owner, user="lab_shadow", password=pw)
    app = env.app

    @app.get(API)
    def list_results(request: Request):
        with scope(env, request, ROLES) as (_, x, _), private(env) as c:
            plan = state(c)
            at = c.execute("select clock_timestamp() t").fetchone()["t"]
            pairs = [
                dict(r["payload"], label=labels(c, r["eval_id"], at))
                for r in c.execute(
                    "select eval_id,payload from p3_shadow_pair order by created_at desc,eval_id desc limit 30"
                ).fetchall()
            ]
            event(c, x.actor, "QUERY", plan["revision"])
            return dict(plan, pairs=pairs, simulation=True)

    @app.post(API + "/labels")
    def annotate(request: Request, data: dict):
        with scope(env, request, ROLES, write=True) as (_, x, idem), private(env) as c:
            return command(c, x, idem, "LABEL", data, lambda: record_label(c, x, data))

    @app.post(API + "/control")
    def toggle(request: Request, data: dict):
        with scope(env, request, ROLES, write=True) as (_, x, idem), private(env) as c:
            return command(c, x, idem, "CONTROL", data, lambda: control(c, x, data))

    @app.post(API + "/capture")
    def collect(request: Request, data: dict):
        with scope(env, request, ROLES, write=True) as (_, x, idem):
            require(not data, 422, "BODY")
        with private(env) as c:
            return command(c, x, idem, "CAPTURE", data, lambda: dict(added=capture(env)))

    @app.get(API + "/report")
    def report(request: Request):
        with scope(env, request, ROLES):
            pass
        values = model.experiment()
        with scope(env, request, ROLES) as (_, x, _), private(env) as c:
            event(c, x.actor, "REPORT", values["model"]["id"])
            return {k: v for k, v in values.items() if k != "blind_draws"}

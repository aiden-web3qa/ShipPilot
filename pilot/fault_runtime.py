"""H09 fault boundaries for the authenticated, single-site simulation."""

from uuid import uuid4

from core import cases, uow
from core.common import digest, now
from core.db import isolated
from phase2 import jobs


def install(env):
    """Called once per generation, prior to starting the loopback HTTP server."""
    env.assist.fault_env = env
    env.graph_provider.monitor = True


def blocked(env, *components):
    repo = getattr(env, "repo", None)
    return bool(repo and set(components).intersection(repo.data.get("faults", {}).get("isolated", [])))


def signal(env, component):
    """Caller owns the installation lock. Never call inside a business transaction."""
    report = getattr(env, "fault_signal", None)
    if report and not blocked(env, component):
        report(component)


def isolate(env, components):
    """Convert only unresolved jobs. The delivery journal remains intact for audit."""
    if not set(components).intersection(("queue", "model")):
        return 0
    count = 0
    # Startup precedes opening the ASGI connection pool.
    with isolated(env.dsns["api"], "DEMO", "ship_api") as c:
        pending = c.execute(
            """select t.return_id,t.task_id from p2_task t join return_case r using(tenant_id,return_id)
            where t.tenant_id='DEMO' and r.shop_id='SHOP-A' and t.status='PENDING'
            order by t.return_id,t.task_id"""
        ).fetchall()
        for row in pending:
            # Follow the ordinary adjudication lock order: case before task.
            cases.case(c, row["return_id"], ["SHOP-A"])
            task = c.execute(
                """update p2_task set status='MANUAL',reason='COMPONENT_ISOLATED',
                revision=revision+1,decided_at=clock_timestamp()
                where tenant_id='DEMO' and task_id=%s and status='PENDING' returning *""",
                (row["task_id"],),
            ).fetchone()
            if task:
                jobs.event(c, uow.Context("DEMO", "assist-worker", str(uuid4())), task, "MANUAL")
                count += 1
    return count


def metrics(env):
    with isolated(env.dsns["api"], "DEMO", "ship_api") as c:
        return c.execute(
            """select count(*) filter(where t.status='PENDING') pending,
            count(*) filter(where t.status='MANUAL' and t.manual is null
              and r.version=t.case_version and r.round_no=t.round_no
              and r.status not in ('CLOSED','CANCELLED','DECIDED')
              and not exists(select 1 from p2_task n where n.tenant_id=t.tenant_id
                and n.return_id=t.return_id and n.kind=t.kind and n.input_version>t.input_version)) manual,
            (select count(*) from p3_timeproof where tenant_id='DEMO' and shop_id='SHOP-A'
            and state in ('QUEUED','TSA_PENDING')) stamps
            from p2_task t join return_case r using(tenant_id,return_id)
            where t.tenant_id='DEMO' and r.shop_id='SHOP-A'"""
        ).fetchone()


def _model(env):
    from phase2 import ocr, vision
    from phase3 import shadow_model

    label = ocr.recognize(ocr.demo_photo("match"), ["IN-9016"], "F-28")
    if any(label[k]["matched"] is not True for k in ("tracking", "seal")):
        return False
    with isolated(env.dsns["api"], "DEMO", "ship_api") as c, c.transaction(force_rollback=True):
        result = vision.analyze(c, "DEMO", "SHOP-A", "probe-" + uuid4().hex, vision.demo_photo(), 1)
        if result["candidates"] < 1 or result["space_id"] != vision.SPACE:
            return False
    prediction = shadow_model.predict(shadow_model.demo(17)["snap"])
    return not prediction.get("fallback") and "score" in prediction


def probe(env, component):
    """No delivery, case update, retained analysis, graph cursor or timeproof."""
    try:
        if component == "queue":
            engine = env.assist
            if not engine.enabled or engine.paused or engine.mode != "local":
                return False
            # Check actual durable dispatch queries, but never invoke a consumer.
            return all(isinstance(engine.due(k), list) for k in ("OCR", "COMPARE"))
        if component == "model":
            return env.assist.enabled and _model(env)
        if component == "graph":
            with isolated(env.dsns["api"], "DEMO", "ship_api") as c, c.transaction(force_rollback=True):
                result = env.graph_provider.compare(c, "DEMO", "SHOP-A", "probe-" + uuid4().hex)
                return result["equal"] and not result["truncated"] and result["node_count"] > 0
        if component == "stamp":
            from phase3.timeproof import current_tsa
            from phase3.timeproof_tsa import query

            tsa = current_tsa(env)
            fingerprint = digest(["fault-probe", uuid4().hex])
            start = now()
            req = query(fingerprint)
            reply = tsa.issue(req)
            return tsa.verify(req, reply, fingerprint, start).get("verified") is True
    except Exception:
        return False
    return False

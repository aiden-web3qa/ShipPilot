"""On-demand, bounded visual checks, separate from the authoritative case workflow."""

import sqlite3
import threading
from urllib.parse import urlencode
from uuid import uuid4

import psycopg
from starlette.responses import Response

from core.common import Problem, digest, require, utc
from pilot import advice_facts as facts
from pilot import advice_model as model
from pilot import advice_store as store
from pilot import switch_policy
from pilot.chain_queue import COMMAND, enabled
from pilot.identity import reply

BASE = {"source", "oid", "cid", "action", "command_id", "basis"}
OPTIONS = {
    "start": {"mode", "selection", "confirm", "hashes"},
    "cancel": {"job"},
    "feedback": {"job", "opinion", "note"},
}
MAX_ACTIVE = 2


def check(ok):
    require(ok, 422, "AI_FIELDS")


def allowed(repo):
    return (
        enabled(repo, "assist")
        and enabled(repo, "central")
        and enabled(repo, "exports")
        and not switch_policy.suspended(repo.env, "assist")
        and not {"queue", "model"}.intersection(repo.data.get("faults", {}).get("isolated", ()))
    )


def scope_of(data):
    scope = tuple(data[k] for k in ("source", "oid", "cid"))
    check(all(type(k) is str and 0 < len(k) <= 128 and k.isprintable() for k in scope))
    return scope


def access(user):
    rights = set(user["permissions"])
    require(
        user.get("tenant") == "DEMO"
        and user.get("shop") == "SHOP-A"
        and user.get("warehouse") == "WH1"
        and rights & {"risk", "manage"}
        and not user["must_change"],
        403,
        "AI_DENIED",
    )
    return rights


def media_allowed(repo, inputs):
    return enabled(repo, "exports") and all(
        photo["origin"] == "claim" or enabled(repo, "RC-02" if photo["origin"] == "return" else "ST-03")
        for photo in inputs
    )


def tabulate(events):
    result = {}
    for entry in events:
        result.setdefault(entry["job"], {})[entry["action"]] = entry
    return result


def state(c, repo, ctx, rights):
    events = store.entries(c, ctx["scope"])
    table = tabulate(events)
    config = model.settings()
    running = getattr(repo, "advice_active", {})
    stamp = utc(store.clock(c))
    jobs = []
    for key, group in reversed(list(table.items())[-20:]):
        initial = group["start"]
        body = initial["body"]
        finish = group.get("finish", {}).get("body")
        pending = key in running and "cancel" not in group and not finish
        stale = body["basis"] != ctx["basis"] or ctx["locked"] or not media_allowed(repo, body["inputs"])
        issue = None
        if stale:
            phase = "STALE"
        elif "cancel" in group:
            phase = "CANCELLED"
        elif finish:
            issue = finish.get("issue")
            phase = "TIMEOUT" if finish["late"] or issue == "QUEUE_TIMEOUT" else "FAILED" if issue else "DONE"
        elif not pending:
            phase = "INTERRUPTED"
        elif stamp >= body["deadline"]:
            phase = "TIMEOUT"
        else:
            phase = "RUNNING"
        feedback = group.get("feedback")
        visible = finish and not stale and not issue
        jobs.append(
            dict(
                id=key,
                mode=body["mode"],
                actor=initial["actor"],
                at=initial["at"],
                deadline=body["deadline"],
                phase=phase,
                pending=pending,
                issue=None if stale else issue,
                version=body["version"],
                prompt=body["prompt"],
                model=body["model"],
                completed=group.get("finish", {}).get("at"),
                sources=[]
                if stale
                else [
                    {k: s[k] for k in ("id", "origin", "label", "area", "sent_hash", "version")}
                    for s in body["inputs"]
                ],
                result=finish.get("result") if visible else None,
                feedback=dict(
                    actor=feedback["actor"],
                    at=feedback["at"],
                    note=feedback["body"]["note"],
                    opinion=feedback["body"]["opinion"],
                )
                if feedback and not stale
                else None,
            )
        )
    can_cloud = {"manage", "approve"} <= rights
    meter=getattr(repo,"meter",None)
    if meter and can_cloud:
        totals=meter.summary()
        if totals["blocked"]:
            config["enabled"]=False
    return dict(
        oid=ctx["scope"][1],
        cid=ctx["scope"][2],
        source=ctx["scope"][0],
        basis=ctx["basis"],
        available=allowed(repo) and not ctx["locked"],
        simulated_input=True,
        production_open=False,
        policy=dict(**config, authorized=can_cloud, used=max(store.used(c), totals["today"] if meter else 0) if can_cloud else None),
        photos=facts.available(ctx["events"], rights) if not ctx["locked"] else [],
        measures=facts.measures(ctx),
        jobs=jobs,
    )


def active(c, repo, ctx, events, job):
    group = tabulate(events).get(job)
    return (
        group
        and len(group) == 1
        and group["start"]["body"]["basis"] == ctx["basis"]
        and not ctx["locked"]
        and allowed(repo)
    )


def work(repo, env, scope, job, mode, photos, token):
    # Capture no request or user object. A restart never silently replays a cloud request.
    try:
        with env.freeze:
            if repo.stopped.is_set() or repo.env is not env:
                return
            with psycopg.connect(env.owner) as c:
                c.execute("set local timezone='Asia/Shanghai'")
                c.execute("set local lock_timeout='5s'")
                events = store.entries(c, scope)
                ctx = facts.load(c, scope)
                if not active(c, repo, ctx, events, job):
                    return
                actor = env.accounts.principal(token, touch=False)
                rights = access(actor)
                start = tabulate(events)[job]["start"]["body"]
                if not media_allowed(repo, start["inputs"]):
                    return
                if mode == "CLOUD" and not {"manage", "approve"} <= rights:
                    return
                if not rights & {"manage", "originals"} and any(
                    x["origin"] != "claim" for x in start["inputs"]
                ):
                    return
                if utc(store.clock(c)) >= start.get("send_by", start["deadline"]):
                    store.append(
                        c, scope, events, job, str(uuid4()), "system", "finish", dict(issue="QUEUE_TIMEOUT")
                    )
                    repo.change()
                    return
        meter = getattr(repo,"meter",None) if mode=="CLOUD" else None
        try:
            if meter:
                meter.book(job,model.settings()["limit"])
            try:
                outcome = (model.cloud if mode == "CLOUD" else model.simulate)(photos)
            except Exception as exc:
                if meter:
                    meter.finish(job, exc.usage if isinstance(exc, model.ProviderError) else None, False)
                raise
            if meter:
                meter.finish(job,outcome.get("usage"),True)
            if mode == "CLOUD":
                outcome = model.for_review(outcome, photos)
            for row, jpg in zip(outcome["frames"], photos, strict=True):
                row["barcode"], row["scan"] = model.barcode(jpg)
            result = dict(result=outcome)
        except Problem as exc:
            result = dict(issue=exc.code)
        except model.ProviderError as exc:
            result = dict(issue=str(exc))
        except Exception:
            result = dict(issue="UNAVAILABLE")
        with env.freeze:
            if repo.stopped.is_set() or repo.env is not env:
                return
            with psycopg.connect(env.owner) as c:
                c.execute("set local timezone='Asia/Shanghai'")
                c.execute("set local lock_timeout='5s'")
                events = store.entries(c, scope)
                ctx = facts.load(c, scope)
                if not active(c, repo, ctx, events, job):
                    return
                if not media_allowed(repo, start["inputs"]):
                    return
                if "result" in result:
                    outcome["findings"] = facts.findings(ctx, start["inputs"], outcome["frames"])
                store.append(c, scope, events, job, str(uuid4()), "system", "finish", result)
                repo.change()
    except Exception:
        # No provider response, secret, original bytes or exception text in application logs.
        # The immutable start record will be shown as interrupted and remains auditable.
        return
    finally:
        with env.freeze:
            if repo.env is env:
                repo.advice_active.pop(job, None)


def start_job(c, repo, ctx, events, rights, data):
    mode = data["mode"]
    check(mode in ("CLOUD", "DEMO") and type(data["confirm"]) is bool)
    check(mode != "DEMO" or not data["confirm"])
    if not hasattr(repo, "advice_active"):
        repo.advice_active = {}
    if mode == "CLOUD":
        require({"manage", "approve"} <= rights, 403, "AI_DENIED")
        require(data["confirm"], 422, "AI_CONSENT")
        config = model.settings()
        require(config["enabled"], 409, "AI_DISABLED")
        if getattr(repo,"meter",None):
            totals=repo.meter.summary()
            require(not totals["blocked"],429,"AI_COST")
            require(totals["today"]<config["limit"],429,"AI_BUDGET")
        require(store.used(c) < config["limit"], 429, "AI_BUDGET")
    require(ctx["scope"] not in repo.advice_active.values(), 409, "AI_BUSY")
    require(len(repo.advice_active) < MAX_ACTIVE, 429, "AI_OVERLOAD")
    inputs, images = facts.render(c, ctx, rights, data["selection"])
    require(media_allowed(repo, inputs), 409, "AI_HOLD")
    require(data["hashes"] == [s["sent_hash"] for s in inputs], 409, "AI_PREVIEW")
    for group in reversed(list(tabulate(events).values())):
        old = group["start"]["body"]
        if (
            old["basis"] == ctx["basis"]
            and old["mode"] == mode
            and old["model"]==(model.MODEL if mode=="CLOUD" else "simulator-1")
            and old["inputs"] == inputs
            and old["prompt"] == model.PROMPT
        ):
            require("result" not in group.get("finish", {}).get("body", {}), 409, "AI_DUPLICATE")
            break
    return dict(
        mode=mode,
        hosted=mode=="CLOUD" and getattr(repo, "site", None) is not None,
        inputs=inputs,
        confirmed=data["confirm"],
        version=model.VERSION,
        prompt=model.PROMPT,
        model=model.MODEL if mode == "CLOUD" else "simulator-1",
    ), images


def command(c, repo, rights, who, cmd, b):
    op = b.get("action")
    check(type(op) is str and op in OPTIONS and set(b) == BASE | OPTIONS[op])
    check(isinstance(cmd, str) and COMMAND.fullmatch(cmd) and b["command_id"] == cmd)
    scope = scope_of(b)
    key = digest(b)
    if store.exists(c):
        prev = c.execute(
            "select actor,body->>'request',job::text from ship_advice.advice_event where command=%s", (cmd,)
        ).fetchone()
        if prev:
            require(prev[:2] == (who, key), 409, "AI_CONFLICT")
            return dict(job=prev[2], replayed=True), None
    ctx = facts.load(c, scope)
    require(enabled(repo, "central"), 409, "AI_HOLD")
    events = store.entries(c, scope)
    payload = None
    if op != "cancel":
        require(ctx["basis"] == b["basis"], 409, "AI_CHANGED")
        require(allowed(repo) and not ctx["locked"], 409, "AI_HOLD")
    if op == "start":
        job = cmd
        body, images = start_job(c, repo, ctx, events, rights, b)
        payload = (scope, job, b["mode"], images)
    else:
        job = b["job"]
        check(type(job) is str and COMMAND.fullmatch(job))
        group = tabulate(events).get(job)
        require(group, 404, "AI_UNKNOWN")
        origin = group["start"]
        if op == "cancel":
            require(who == origin["actor"] or "manage" in rights, 403, "AI_DENIED")
            require(len(group) == 1, 409, "AI_FINISHED")
            body = {}
        else:
            require(origin["body"]["basis"] == ctx["basis"], 409, "AI_CHANGED")
            require(media_allowed(repo, origin["body"]["inputs"]), 409, "AI_HOLD")
            require(
                "result" in group.get("finish", {}).get("body", {}) and "feedback" not in group,
                409,
                "AI_FINISHED",
            )
            note = b["note"]
            check(
                b["opinion"] in ("USE", "CORRECT", "DISMISS")
                and type(note) is str
                and note.isprintable()
                and 4 <= len(note.strip()) <= 240
            )
            body = dict(note=note.strip(), opinion=b["opinion"])
    if not store.exists(c):
        store.create(c)
    store.append(c, scope, events, job, cmd, who, op, dict(body, basis=ctx["basis"], request=key))
    repo.change()
    return dict(job=job, replayed=False), payload


def handle(repo, req, user, data):
    require(not getattr(repo, "node_station", None), 403, "AI_DENIED")
    rights = access(user)
    check(
        (req.method, req.url.path)
        in [("GET", "/advice/state"), ("GET", "/advice/preview"), ("POST", "/advice/actions")]
    )
    params = dict(req.query_params)
    try:
        with psycopg.connect(repo.env.owner) as c:
            c.execute("set local timezone='Asia/Shanghai'")
            c.execute("set local lock_timeout='5s'")
            c.execute("set local statement_timeout='30s'")
            if req.method == "GET":
                scope = scope_of(params) if {"source", "oid", "cid"} <= params.keys() else None
                check(scope)
                ctx = facts.load(c, scope)
                if req.url.path == "/advice/state":
                    check(set(params) == {"source", "oid", "cid"})
                    return reply(state(c, repo, ctx, rights))
                check(set(params) == {"source", "oid", "cid", "id", "basis", "area"})
                require(allowed(repo) and not ctx["locked"], 409, "AI_HOLD")
                require(ctx["basis"] == params["basis"], 409, "AI_CHANGED")
                parts = params["area"].split(",")
                check(
                    len(parts) == 4 and all(1 <= len(n) <= 3 and n.isascii() and n.isdigit() for n in parts)
                )
                sources, pictures = facts.render(
                    c, ctx, rights, [dict(id=params["id"], area=list(map(int, parts)))]
                )
                if sources[0]["origin"] != "claim":
                    require(
                        enabled(repo, "ST-03" if sources[0]["origin"] == "shipping" else "RC-02"),
                        409,
                        "AI_HOLD",
                    )
                return Response(
                    pictures[0],
                    media_type="image/jpeg",
                    headers={
                        "Cache-Control": "private, no-store",
                        "X-Content-Type-Options": "nosniff",
                        "X-Preview-SHA256": sources[0]["sent_hash"],
                        "Content-Security-Policy": "default-src 'none'",
                    },
                )
            check(not params and len(req.headers.getlist("idempotency-key")) == 1)
            outcome, payload = command(
                c, repo, rights, user["username"], req.headers.get("idempotency-key"), data
            )
        if payload:
            scope, job, mode, images = payload
            env = repo.env
            token = req.cookies.get("ship_" + env.boot.replace("-", ""), "")
            worker = threading.Thread(
                target=work,
                args=(repo, env, scope, job, mode, images, token),
                name="wh1-visual",
                daemon=True,
            )
            repo.advice_active[job] = scope
            try:
                worker.start()
            except RuntimeError:
                repo.advice_active.pop(job, None)
        response = reply(outcome, 202 if payload else 200)
        if data["action"] == "start":
            response.headers["Location"] = "/advice/state?" + urlencode(
                {k: data[k] for k in ("source", "oid", "cid")}
            )
        return response
    except (ValueError, TypeError, OverflowError, UnicodeError) as exc:
        raise Problem(422, "AI_FIELDS") from exc
    except (psycopg.Error, sqlite3.Error, OSError, KeyError, RuntimeError) as exc:
        raise Problem(409, "AI_STORAGE") from exc

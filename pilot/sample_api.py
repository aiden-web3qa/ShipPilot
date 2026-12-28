"""Scoped sample intake, blinded independent review, withdrawal and opt-in evaluation."""

import re
import sqlite3
import threading
from hashlib import sha256
from uuid import uuid4
import psycopg
from psycopg.rows import dict_row

from core.common import Problem, digest, now, require, utc
from pilot import advice_api, advice_model as model, sample_store as store
from pilot import sample_rules as rules
from pilot.identity import reply
from pilot.sample_rules import check

BASE = {"action", "command_id"}
ITEM = BASE | {"sid", "revision"}
RUNNING = {}
LIMIT = 16


def manager(user):
    return {"approve", "manage"} <= set(user["permissions"])


def access(repo, user):
    require(not getattr(repo, "node_station", None), 403, "SAMPLE_DENIED")
    advice_api.access(user)
    require(manager(user) or "risk" in user["permissions"], 403, "SAMPLE_DENIED")


def fingerprint(v):
    check(type(v) is str and re.fullmatch("[0-9a-f]{64}", v))
    return v


def identifier(v):
    check(type(v) is str and re.fullmatch("[0-9a-f]{32}", v))
    return v


def revoked(repo, fp):
    return repo.home / "sample-withdrawals" / fingerprint(fp)


def purge(c, repo):
    # Withdrawal markers are outside replaceable generations. Never re-enable a restored image.
    folder = repo.home / "sample-withdrawals"
    if not folder.exists():
        return False
    hashes = [f.name for f in folder.iterdir() if re.fullmatch("[0-9a-f]{64}", f.name)]
    if not hashes:
        return
    rows = c.execute(
        "select sid from ship_samples.sample_item where state!='WITHDRAWN' and fingerprint=any(%s)", (hashes,)
    ).fetchall()
    for (sid,) in rows:
        item = store.get(c, sid, True)
        item.update(state="WITHDRAWN", photo=None, votes=[], truth=None, result=None)
        store.append(c, item, "system", "purge", str(uuid4()), item["fingerprint"])
    return bool(rows)


def new(c, repo, photo, origin, command, signature, who, truth=None):
    kind, stage, cohort = origin["kind"], origin["stage"], origin["cohort"]
    check(kind in rules.KINDS and stage in rules.STAGES)
    partition = rules.split(cohort)
    if truth is not None:
        partition = "TEST"
    fp = sha256(photo).hexdigest()
    require(not revoked(repo, fp).exists(), 409, "SAMPLE_WITHDRAWN")
    require(
        not c.execute("select 1 from ship_samples.sample_item where fingerprint=%s", (fp,)).fetchone(),
        409,
        "SAMPLE_DUPLICATE",
    )
    require(
        not c.execute(
            """select 1 from ship_samples.sample_item where cohort=%s and
                            (kind<>%s or partition_name<>%s)""",
            (cohort, kind, partition),
        ).fetchone(),
        409,
        "SAMPLE_COHORT",
    )
    item = dict(
        sid=uuid4().hex,
        stamp=utc(now()),
        kind=kind,
        stage=stage,
        cohort=cohort,
        partition_name=partition,
        permit=origin["permit"],
        cloud=origin["cloud"],
        fingerprint=fp,
        photo=photo,
        state="READY" if truth else "OPEN",
        votes=[],
        truth=truth,
        result=None,
        revision=0,
    )
    store.append(c, item, who, "seed" if truth else "add", command, signature)
    return item["sid"]


def live_result(item):
    result = item["result"]
    if result and result["status"] == "RUNNING" and result["job"] not in RUNNING:
        return dict(result, status="INTERRUPTED")
    if result and result["prompt"] != model.PROMPT:
        return dict(status="OUTDATED")
    return result


def evaluate(repo, env, token, sid, job):
    """Do not hold the gateway lock during a network request. Do not replay a failed call."""
    meter = repo.meter
    try:
        try:
            with env.freeze:
                if repo.stopped.is_set() or repo.env is not env:
                    return
                with psycopg.connect(env.owner) as c:
                    item = store.get(c, sid)
                if item["state"] != "READY" or not item["result"] or item["result"]["job"] != job:
                    return
                user = env.accounts.principal(token, touch=False)
                access(repo, user)
                require(
                    manager(user) and item["cloud"] and not revoked(repo, item["fingerprint"]).exists(),
                    403,
                    "SAMPLE_DENIED",
                )
                require(advice_api.allowed(repo), 409, "AI_HOLD")
                meter.book(job, model.settings()["limit"])
            try:
                reply_ = model.cloud([item["photo"]])
            except Exception as exc:
                meter.finish(job, exc.usage if isinstance(exc, model.ProviderError) else None, False)
                raise
            meter.finish(job, reply_.get("usage"), True)
            frame = reply_["frames"][0]
            mistakes = rules.classify(item["truth"], frame)
            # No provider text or label values are stored. A guessed code is counted as an error.
            result = dict(
                status="DONE",
                tokens=reply_["tokens"],
                ms=reply_.get("elapsed_ms"),
                observed={k: frame[k] for k in rules.FIELDS},
                confidence=frame["confidence"],
                **mistakes,
            )
        except (model.ProviderError, Problem) as exc:
            from pilot.recognition import FAILURES

            result = dict(
                status="FAILED",
                issue=str(exc) if str(exc) in FAILURES | {"AI_HOLD", "SAMPLE_DENIED"} else "UNAVAILABLE",
            )
        except Exception:
            result = dict(status="FAILED", issue="UNAVAILABLE")
        with env.freeze:
            if repo.stopped.is_set() or repo.env is not env:
                return
            with psycopg.connect(env.owner) as c:
                item = store.get(c, sid, True)
                if (
                    item["state"] != "READY"
                    or not item["result"]
                    or item["result"]["job"] != job
                    or revoked(repo, item["fingerprint"]).exists()
                ):
                    return
                if not advice_api.allowed(repo):
                    result = dict(status="FAILED", issue="AI_HOLD")
                item["result"].update(result)
                store.append(c, item, "system", "finish", str(uuid4()), digest(item["result"]))
                repo.change()
    except Exception:
        # The initial event and any reserved usage remain durable; interrupted attempts require review.
        return
    finally:
        with env.freeze:
            RUNNING.pop(job, None)


def command(c, repo, user, data):
    cmd = data["command_id"]
    check(
        type(cmd) is str
        and re.fullmatch("[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", cmd)
    )
    op = data["action"]
    who = user["username"]
    require(manager(user) or op == "label", 403, "SAMPLE_DENIED")
    signature = digest(data)
    seen = c.execute(
        "select sid,actor,request from ship_samples.sample_event where command=%s", (cmd,)
    ).fetchone()
    if seen:
        require(seen[1:] == (who, signature), 409, "SAMPLE_CONFLICT")
        return dict(sid=seen[0], replayed=True), None
    job = None
    if op == "seed":
        check(set(data) == BASE)
        require(
            not c.execute("select 1 from ship_samples.sample_event where action='seed'").fetchone(),
            409,
            "SAMPLE_SEEDED",
        )
        for i, (case, photo) in enumerate(rules.challenges()):
            obj = dict(
                kind="DEMO", stage=case["stage"], permit=case["id"], cloud=True, cohort=f"LOT-FF000000{i:02X}"
            )
            sid = new(c, repo, photo, obj, cmd if not i else str(uuid4()), signature, who, case["truth"])
            if not i:
                first = sid
        sid = first
    elif op == "add":
        check(
            set(data)
            == BASE
            | {"kind", "stage", "cohort", "permit", "cloud", "masked", "consent", "fingerprint", "region"}
        )
        require(data["masked"] is True and data["consent"] is True, 422, "SAMPLE_CONSENT")
        check(type(data["cloud"]) is bool and type(data["permit"]) is str)
        if data["kind"] == "REAL":
            check(re.fullmatch("AUTH-[A-F0-9]{10}", data["permit"]))
            rules.reject_fixture(data["region"])
        else:
            check(data["permit"] == "DEMO")
        check(not data["cohort"].startswith("LOT-FF000000"))
        photo = rules.sanitize(data["region"])
        require(fingerprint(data["fingerprint"]) == sha256(photo).hexdigest(), 409, "SAMPLE_PREVIEW")
        sid = new(c, repo, photo, data, cmd, signature, who)
    else:
        sid = identifier(data["sid"])
        item = store.get(c, sid, True)
        require(type(data["revision"]) is int and data["revision"] == item["revision"], 409, "SAMPLE_STALE")
        require(item["state"] != "WITHDRAWN", 409, "SAMPLE_WITHDRAWN")
        if op == "label":
            check(set(data) == ITEM | {"truth"})
            require(item["state"] in ("OPEN", "SECOND"), 409, "SAMPLE_STATE")
            require(all(x["by"] != who for x in item["votes"]), 409, "SAMPLE_REVIEWER")
            truth = rules.ref(data["truth"])
            item["votes"].append(dict(by=who, value=truth))
            if len(item["votes"]) == 1:
                item["state"] = "SECOND"
            elif item["votes"][0]["value"] == truth:
                item.update(state="READY", truth=truth)
            else:
                item["state"] = "CONFLICT"
        elif op == "resolve":
            check(set(data) == ITEM | {"choice"} and type(data["choice"]) is int and data["choice"] in (0, 1))
            require(item["state"] == "CONFLICT", 409, "SAMPLE_STATE")
            item.update(state="READY", truth=item["votes"][data["choice"]]["value"])
        elif op == "withdraw":
            check(set(data) == ITEM | {"confirm"} and data["confirm"] is True)
            marker = revoked(repo, item["fingerprint"])
            marker.parent.mkdir(mode=0o700, exist_ok=True)
            marker.touch(mode=0o600, exist_ok=True)
            item.update(state="WITHDRAWN", truth=None, photo=None, result=None, votes=[])
        elif op == "evaluate":
            check(set(data) == ITEM | {"confirm", "fingerprint"})
            require(advice_api.allowed(repo), 409, "AI_HOLD")
            require(
                data["confirm"] is True
                and item["cloud"]
                and fingerprint(data["fingerprint"]) == item["fingerprint"],
                403,
                "SAMPLE_CONSENT",
            )
            require(item["state"] == "READY", 409, "SAMPLE_STATE")
            old = live_result(item)
            require(not old or old["status"] in ("FAILED", "OUTDATED", "INTERRUPTED"), 409, "AI_DUPLICATE")
            require(
                getattr(repo, "site", None) and getattr(repo, "meter", None) and model.settings()["enabled"],
                409,
                "AI_DISABLED",
            )
            totals = repo.meter.summary()
            require(not totals["blocked"], 429, "AI_COST")
            require(totals["today"] < model.settings()["limit"], 429, "AI_BUDGET")
            require(not RUNNING, 429, "AI_OVERLOAD")
            job = "qa:sample:" + cmd
            item["result"] = dict(
                status="RUNNING", job=job, prompt=model.PROMPT, model=model.MODEL, effort=model.EFFORT
            )
        else:
            raise Problem(422, "SAMPLE_FIELDS")
        store.append(c, item, who, op, cmd, signature)
    repo.change()
    return dict(sid=sid, replayed=False), job


def state(c, repo, user, params):
    check(set(params) <= {"kind", "stage", "page", "state", "split", "sid"})
    kind = params.get("kind", "DEMO")
    stage = params.get("stage", "")
    status = params.get("state", "")
    partition = params.get("split", "")
    check(
        kind in rules.KINDS
        and (not stage or stage in rules.STAGES)
        and (not status or status in rules.STATES)
    )
    check(not partition or partition in rules.SPLITS)
    check(re.fullmatch("[1-9][0-9]{0,5}", params.get("page", "1")))
    page = int(params.get("page", "1"))
    filters = "kind=%s and (%s='' or stage=%s) and (%s='' or partition_name=%s)"
    args = (kind, stage, stage, partition, partition)
    counts = dict(
        c.execute(
            "select state,count(*) from ship_samples.sample_item where " + filters + " group by state", args
        ).fetchall()
    )
    stats = []
    for p in rules.SPLITS:
        sub = c.execute(
            """select count(*),count(*) filter(where (result->>'passed')::boolean),
             count(*) filter(where (result->>'miss')::boolean),count(*) filter(where (result->>'false_alarm')::boolean),
             count(*) filter(where (result->>'abstained')::boolean) from ship_samples.sample_item
             where kind=%s and partition_name=%s and (%s='' or stage=%s) and state='READY'
             and result->>'status'='DONE' and result->>'prompt'=%s""",
            (kind, p, stage, stage, model.PROMPT),
        ).fetchone()
        stats.append(dict(zip(("evaluated", "passed", "miss", "false_alarm", "abstained"), sub), split=p))
    where = filters + " and (%s='' or state=%s)"
    with c.cursor(row_factory=dict_row) as cur:
        rows = cur.execute(
            """select sid,stamp,state,stage,cohort,partition_name,revision,permit,cloud,
            result->>'status' as assessment,result->>'prompt' as prompt,result->'passed' as passed,result->>'job' as job
            from ship_samples.sample_item where """
            + where
            + " order by stamp desc,sid limit %s offset %s",
            (*args, status, status, LIMIT, (page - 1) * LIMIT),
        ).fetchall()
        for row in rows:
            if row.pop("job") not in RUNNING and row["assessment"] == "RUNNING":
                row["assessment"] = "INTERRUPTED"
            if row.pop("prompt") not in (None, model.PROMPT):
                row.update(assessment="OUTDATED", passed=None)
    item = None
    if "sid" in params:
        item = store.get(c, identifier(params["sid"]))
        require(item["kind"] == kind, 404, "SAMPLE_UNKNOWN")
        item["result"] = live_result(item)
        item["mine"] = any(v["by"] == user["username"] for v in item["votes"])
        if item["state"] == "SECOND":
            item["votes"] = []
        photo = item.pop("photo")
        if photo:
            item.update(rules.preview(photo))
        with c.cursor(row_factory=dict_row) as cur:
            item["history"] = cur.execute(
                "select actor,action,stamp,seq from ship_samples.sample_event where sid=%s order by seq",
                (item["sid"],),
            ).fetchall()
    return dict(
        kind=kind,
        rows=rows,
        counts=counts,
        total=counts.get(status, 0) if status else sum(counts.values()),
        page=page,
        limit=LIMIT,
        stats=stats,
        item=item,
        manager=manager(user),
        online=bool(getattr(repo, "site", None) and model.settings()["enabled"] and advice_api.allowed(repo)),
        seeded=bool(c.execute("select 1 from ship_samples.sample_event where action='seed'").fetchone()),
        options={k: model.OPTIONS[k] for k in rules.FIELDS if k != "count"},
    )


def handle(repo, req, user, data):
    access(repo, user)
    path = req.url.path
    if req.method == "POST" and path == "/samples/preview":
        require(manager(user) and not req.query_params, 403, "SAMPLE_DENIED")
        return reply(rules.preview(rules.sanitize(data)))
    read = req.method == "GET" and path == "/samples/state"
    check(read or (req.method == "POST" and path == "/samples/actions" and not req.query_params))
    job = None
    try:
        with psycopg.connect(repo.env.owner) as c:
            c.execute("set local statement_timeout='30s'")
            fresh = not store.exists(c)
            store.prepare(c)
            purged = purge(c, repo)
            if purged or fresh:
                repo.change()
            if read:
                output = state(c, repo, user, dict(req.query_params))
            else:
                check(
                    BASE <= set(data)
                    and len(req.headers.getlist("idempotency-key")) == 1
                    and req.headers.get("idempotency-key") == data["command_id"]
                )
                output, job = command(c, repo, user, data)
        if job:
            token = req.cookies.get("ship_" + repo.env.boot.replace("-", ""), "")
            worker = threading.Thread(
                target=evaluate,
                args=(repo, repo.env, token, output["sid"], job),
                name="sample-evaluation",
                daemon=True,
            )
            RUNNING[job] = True
            try:
                worker.start()
            except RuntimeError:
                RUNNING.pop(job, None)
        return reply(output, 202 if job else 200)
    except (ValueError, KeyError, TypeError, OverflowError, AttributeError, UnicodeError):
        raise Problem(422, "SAMPLE_FIELDS") from None
    except (psycopg.Error, sqlite3.Error, OSError, RuntimeError):
        raise Problem(409, "SAMPLE_STORAGE") from None

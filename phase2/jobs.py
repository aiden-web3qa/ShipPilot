"""Durable assistance. The database decides deadlines only after both locks are held."""

from datetime import timedelta
from typing import Any
from uuid import uuid4

from psycopg.types.json import Jsonb

from core import audit, cases, uow
from core.common import Problem, require
from core.grants import gate

PHOTO_ROLES = ("RECEIVER", "REVIEWER", "SUPERVISOR")


def authorized(c, r, t):
    gate(c, r["shop_id"], "workers")
    gate(c, r["shop_id"], "read")
    actor = uow.Context(r["tenant_id"], t["actor_id"], str(uuid4()))
    require(r["shop_id"] in cases.shops(c, actor, PHOTO_ROLES), 403, "SCOPE_CHANGED")


def decide(when, deadline, valid, failed):
    if not valid:
        return "SUPERSEDED"
    if when >= deadline:
        return "AI_TIMEOUT"
    return "FAILED" if failed else "READY"


def clock(c):
    return c.execute("select clock_timestamp() t").fetchone()["t"]


def get_task(c, tid, lock=False):
    t = c.execute(
        "select t.*,(select count(*) from p2_attempt a where a.task_id=t.task_id) attempts from p2_task t where t.task_id=%s"
        + (" for update of t" if lock else ""),
        (tid,),
    ).fetchone()
    require(t, 404, "NOT_VISIBLE")
    return t


def current(c, r, t):
    return (
        t["return_id"] == r["return_id"]
        and t["case_version"] == r["version"]
        and t["round_no"] == r["round_no"]
        and not c.execute(
            "select 1 from p2_task where return_id=%s and kind=%s and input_version>%s",
            (r["return_id"], t["kind"], t["input_version"]),
        ).fetchone()
    )


def event(c, x, t, action):
    # Writers hold the parent case lock. Failed transactions consume no stream positions.
    c.execute(
        """insert into p2_change(tenant_id,return_id,seq,task_id,revision)
        select %s,%s,coalesce(max(seq),0)+1,%s,%s from p2_change where return_id=%s""",
        (x.tenant, t["return_id"], t["task_id"], t["revision"], t["return_id"]),
    )
    audit.append(
        c,
        x,
        "P2_" + action,
        str(t["task_id"]),
        dict(version=t["input_version"], kind=t["kind"], status=t["status"], revision=t["revision"]),
    )


def adjudicate(c, r, tid, payload=None, error=None):
    t = get_task(c, tid, True)
    require(t["return_id"] == r["return_id"], 404, "NOT_VISIBLE")
    completion = payload is not None or error is not None
    if completion and (t["attempts"] or t["reason"] == "COMPONENT_ISOLATED"):
        return t
    pending = t["status"] == "PENDING"
    valid = pending and not t["manual"] and current(c, r, t)
    at = clock(c)
    ctx = uow.Context(r["tenant_id"], "assist-worker", str(uuid4()))
    if pending and (completion or not valid or at >= t["deadline_at"]):
        state = decide(at, t["deadline_at"], valid, bool(error))
        reason = {"AI_TIMEOUT": "DEADLINE", "SUPERSEDED": "INPUT_CHANGED", "FAILED": error}.get(state)
        t = c.execute(
            """update p2_task set status=%s,revision=revision+1,result=%s,reason=%s,decided_at=%s
         where task_id=%s returning *,0 attempts""",
            (state, Jsonb(payload) if state == "READY" else None, reason, at, tid),
        ).fetchone()
        event(c, ctx, t, "DECISION")
    if completion:
        outcome = (
            "ON_TIME"
            if t["status"] == "READY"
            else ("FAILED" if t["status"] == "FAILED" else "LATE_OR_OBSOLETE")
        )
        c.execute(
            "insert into p2_attempt values(%s,%s,%s,%s,%s)",
            (r["tenant_id"], tid, outcome, Jsonb(payload) if payload else None, at),
        )
        t["attempts"] = 1
    return t


def create(
    c, x, r, idem, fingerprint, kind, raw, sha, meta, previous, enabled, max_waiting, *, isolated=False
):
    from phase2 import ocr, vision

    last = c.execute(
        "select task_id,input_version from p2_task where return_id=%s and kind=%s order by input_version desc limit 1",
        (r["return_id"], kind),
    ).fetchone()
    require(previous == (last["input_version"] if last else 0), 409, "PHOTO_CHANGED")
    manual = isolated or not enabled
    c.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))", ("p2-lane:" + x.tenant + ":" + kind,))
    count = c.execute(
        "select count(*) n from p2_task where status='PENDING' and kind=%s and return_id<>%s and deadline_at>clock_timestamp()",
        (kind, r["return_id"]),
    ).fetchone()["n"]
    full = count >= max_waiting
    status = "MANUAL" if manual else "AI_TIMEOUT" if full else "PENDING"
    reason = "COMPONENT_ISOLATED" if isolated else "DISABLED" if manual else "OVERLOAD" if full else None
    model = ocr.MODEL_VERSION if kind == "OCR" else vision.SPEC["model"]
    tid = str(uuid4())
    at = clock(c)
    t = c.execute(
        """insert into p2_task(tenant_id,task_id,return_id,kind,case_version,round_no,input_version,
          actor_id,idem,body_hash,source_hash,source_image,source_meta,model_version,status,reason,accepted_at,deadline_at,decided_at)
          values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning *,0 attempts""",
        (
            x.tenant,
            tid,
            r["return_id"],
            kind,
            r["version"],
            r["round_no"],
            previous + 1,
            x.actor,
            idem,
            fingerprint,
            sha,
            raw,
            Jsonb(meta),
            model,
            status,
            reason,
            at,
            None if manual else at + timedelta(seconds=5),
            at if status != "PENDING" else None,
        ),
    ).fetchone()
    if last:
        adjudicate(c, r, last["task_id"])
    if status == "PENDING":
        c.execute("insert into p2_delivery(tenant_id,task_id,kind) values(%s,%s,%s)", (x.tenant, tid, kind))
    event(c, x, t, "PHOTO")
    return t


class Engine:
    """One lab tenant. Only IDs leave this process through the configured broker."""

    def __init__(self, env):
        self.db = env.app.state.db
        self.tenant = "DEMO"
        self.enabled = True
        self.limit = {"OCR": 4, "COMPARE": 3}
        self.paused = False
        self.mode = "local"
        self.failures = 0
        self.fault_env: Any = None

    def isolated(self):
        from pilot.fault_runtime import blocked

        return blocked(self.fault_env, "queue", "model")

    def _model_failure(self, tid):
        from pilot.fault_runtime import signal

        if self.fault_env is not None:
            signal(self.fault_env, "model")
        if not self.isolated():
            self.finish(tid, None, "SOURCE_OR_MODEL_FAILURE")

    def finish(self, tid, value, error):
        with self.db.transaction(self.tenant) as c:
            if self.isolated():
                return get_task(c, tid)
            t = get_task(c, tid)
            r = cases.case(c, t["return_id"])
            if value is not None:
                authorized(c, r, t)
            return adjudicate(c, r, tid, value, error)

    def process(self, tid):
        from hashlib import sha256

        from phase2 import ocr, vision

        if not self.enabled or self.isolated():
            return
        with self.db.transaction(self.tenant) as c:
            t = get_task(c, tid)
            if t["attempts"] or t["status"] == "MANUAL":
                return
            r = cases.case(c, t["return_id"], lock=False)
            try:
                authorized(c, r, t)
            except Problem as exc:
                if exc.status != 403:
                    raise
                return adjudicate(c, cases.case(c, t["return_id"]), tid, error="SOURCE_REVOKED")
            meta = t["source_meta"]
            raw = bytes(t["source_image"])
        try:
            expected = ocr.MODEL_VERSION if t["kind"] == "OCR" else vision.SPEC["model"]
            if t["model_version"] != expected or (
                t["kind"] == "COMPARE" and meta.get("space_id") != vision.SPACE
            ):
                return self.finish(tid, None, "MODEL_CHANGED")
            if sha256(raw).hexdigest() != t["source_hash"]:
                raise ValueError("SOURCE")
            if t["kind"] == "OCR":
                value = ocr.recognize(raw, meta["tracking"], meta["seal"])
                if not self.enabled:
                    return
                self.finish(tid, value, None)
            else:
                with self.db.transaction(self.tenant) as c:
                    # A second delivery must not insert another comparison history.
                    c.execute(
                        "select pg_advisory_xact_lock(hashtextextended(%s,0))", ("compare:" + str(tid),)
                    )
                    locked = get_task(c, tid)
                    if locked["attempts"] or locked["reason"] == "COMPONENT_ISOLATED":
                        return
                    value = vision.analyze(
                        c,
                        self.tenant,
                        r["shop_id"],
                        r["return_id"],
                        raw,
                        t["input_version"],
                        **({"box": meta["box"]} if meta.get("box") else {}),
                    )
                    if not self.enabled or self.isolated():
                        raise Problem(503, "DISABLED")
                    parent = cases.case(c, r["return_id"])
                    # A late comparison must roll back its derived vectors and samples too.
                    if get_task(c, tid, True)["reason"] == "COMPONENT_ISOLATED":
                        raise Problem(409, "COMPONENT_ISOLATED")
                    authorized(c, parent, t)
                    adjudicate(c, parent, tid, value)
        except (ValueError, Problem):
            self.finish(tid, None, "SOURCE_OR_MODEL_FAILURE")
        except OSError:
            self._model_failure(tid)
        except Exception:
            if self.fault_env is None:
                raise
            self._model_failure(tid)

    def due(self, kind):
        from core.db import isolated

        # The H09 startup probe can run before the loopback server opens its pool.
        if self.fault_env is not None and self.db.pool.closed:
            with isolated(self.fault_env.dsns["api"], self.tenant, "ship_api") as c:
                return self._due(c, kind)
        with self.db.transaction(self.tenant) as c:
            return self._due(c, kind)

    @staticmethod
    def _due(c, kind):
        return [
            str(a["task_id"])
            for a in c.execute(
                """select d.task_id from p2_delivery d join p2_task t using(tenant_id,task_id)
            join return_case r using(tenant_id,return_id) join service_gate g using(tenant_id,shop_id)
            where g.workers_enabled and g.read_enabled and d.kind=%s and t.status='PENDING' and d.available_at<=clock_timestamp()
            and t.deadline_at>clock_timestamp() order by t.deadline_at limit 4""",
                (kind,),
            )
        ]

    def dispatch(self, kind, send):
        if self.paused or not self.enabled or self.isolated():
            return
        for tid in self.due(kind):
            if self.isolated():
                return
            send(tid)
            with self.db.transaction(self.tenant) as c:
                c.execute(
                    "update p2_delivery set available_at=clock_timestamp()+interval '2 seconds',send_count=send_count+1 where task_id=%s",
                    (tid,),
                )

    def expire(self):
        if self.isolated():
            return
        with self.db.transaction(self.tenant) as c:
            items = c.execute(
                "select task_id,return_id from p2_task where status='PENDING' and deadline_at<=clock_timestamp() order by deadline_at limit 40"
            ).fetchall()
        for i in items:
            with self.db.transaction(self.tenant) as c:
                adjudicate(c, cases.case(c, i["return_id"]), i["task_id"])

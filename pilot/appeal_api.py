"""Pilot-only case workflow. No network targets or arbitrary file paths are accepted."""

import json
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from time import monotonic
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import Request
from fastapi.responses import Response, StreamingResponse

from core.common import Problem, digest, now, require, utc
from core.evidence.register import uuid_text
from core.grants import gate as shop_gate
from edge.tare import mg
from gateway.stream import bounds
from phase3.access import scope
from pilot import appeal as flow
from pilot import appeal_pack as pack
from pilot import appeal_source as source
from pilot import gate, watch
from pilot.verify_report import sign

FIELDS: dict[str, set[str]] = {op: set() for op in flow.STAGES}
FIELDS.update(BUILD={"platform", *flow.DEFAULT}, SUBMIT={"scenario"}, APPROVE={"reviewed_sha256"})
QUIZ = {
    "START": {"participant"},
    "ANSWER": {"participant", "token", "topic", "delta", "basis"},
    "CANCEL": {"participant", "token"},
}
COMMON = {"case_id", "revision"}
HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
MIME = {"png": "image/png", "pdf": "application/pdf", "mp4": "video/mp4", "zip": "application/zip"}


def valid_case(cid):
    require(isinstance(cid, str) and 1 <= len(cid) <= 160 and cid.isprintable(), 422, "CASE")


def validate(b, kind):
    if kind == "grant":
        fields = {"name"}
    else:
        op = b.get("action")
        schema = FIELDS if kind == "actions" else QUIZ
        require(isinstance(op, str) and op in schema, 422, "ACTION")
        fields = {"action"} | schema[op]
    require(set(b) == COMMON | fields, 422, "FIELDS")
    valid_case(b["case_id"])
    require(type(b["revision"]) is int and 0 <= b["revision"] < 2**53, 422, "REVISION")
    if kind == "reading":
        require(type(b["participant"]) is int and 1 <= b["participant"] <= 10, 422, "PARTICIPANT")
        if "token" in b:
            require(isinstance(b["token"], str) and len(b["token"]) == 36, 422, "TOKEN")
        if "delta" in b:
            require(
                type(b["delta"]) in (int, float)
                and mg(b["delta"]) is not None
                and b["topic"] in ("WEIGHT", "SEAL", "COUNT")
                and b["basis"] in ("NET", "GROSS", "OTHER"),
                422,
                "ANSWER",
            )
    elif kind == "grant":
        require(isinstance(b["name"], str) and 0 < len(b["name"]) < 96, 422, "NAME")
    elif b["action"] == "BUILD":
        require(isinstance(b["platform"], str) and b["platform"] in pack.profiles(), 422, "BAD_PLATFORM")
        require(
            type(b["compact"]) is bool
            and b["mask"] in ("STANDARD", "STRICT")
            and b["mark"] in ("NONE", "SHIP", "SEAL", "RETURN")
            and b["note"] in ("WEIGHT", "SEAL", "COUNT")
            and isinstance(b["positions"], list)
            and len(b["positions"]) == 3
            and all(type(n) is int and 0 <= n <= 100 for n in (*b["positions"], b["x"], b["y"]))
            and b["positions"][0] < b["positions"][1],
            422,
            "APPEAL_SPEC",
        )
    elif b["action"] == "APPROVE":
        require(
            isinstance(b["reviewed_sha256"], str) and len(b["reviewed_sha256"]) == 64,
            422,
            "REVIEW_REQUIRED",
        )
    elif b["action"] == "SUBMIT":
        require(b["scenario"] in ("NORMAL", "REJECTED", "LOST_ACK"), 422, "SCENARIO")
    return digest([kind, b])


@contextmanager
def access(env, request, write=False):
    with scope(
        env, request, ("APPEAL", "SUPERVISOR") if hasattr(env, "accounts") else flow.STAFF, write=write
    ) as (c, x, idem):
        require(
            x.actor == request.state.principal["username"]
            if hasattr(env, "accounts")
            else x.actor in watch.CREW,
            403,
            "APPEAL_SCOPE",
        )
        if write:
            require(not env.pilot_paused, 503, "GATE_CLOSED")
        yield c, x, idem


def fresh(env, c, x, db, cid, strict=False, refresh=False):
    case = source.identify(c, cid)
    st, hist = flow.load(db, case)
    if st["status"] in flow.ACTIVE:
        try:
            src = source.source(env, c, x, cid, strict and not st["demo"])
            require(src["stamp"] == st["stamp"], 409, "SOURCE_CHANGED")
            if st["status"] in ("PENDING", "APPROVED", "PREVIEW"):
                flow.current(st)
        except Problem as exc:
            if exc.status in (403, 404, 503):
                raise
            flow.invalidate(db, st, hist, x.actor, exc.code)
            # Persist invalidation even when the attempted operation must fail.
            db.commit()
            if not refresh:
                raise Problem(409, "SOURCE_CHANGED") from exc
    return st, hist


def reading(db, st, hist, b, actor):
    spec = st["spec"]
    require(st["preview"] and spec["comparable"] and all(st["frames"]), 409, "READING_CLOSED")
    op = b["action"]
    member = b["participant"]
    ref = st["reference"]
    row = db.execute("select * from reader where ref=? and participant=?", (ref, member)).fetchone()
    moment = monotonic()
    info = dict(reference=ref, participant=member)
    if op == "START":
        require(not row or (not row["result"] and moment - row["started"] >= 120), 409, "READER_USED")
        token = str(uuid4())
        db.execute(
            "insert or replace into reader values(?,?,?,?,?,null)", (ref, member, actor, token, moment)
        )
        flow.save(db, st, hist, actor, op, info, False)
        return {"token": token}
    require(
        row and not row["result"] and row["actor"] == actor and row["token"] == b["token"],
        409,
        "READING_CLOSED",
    )
    elapsed = moment - row["started"]
    if op == "CANCEL":
        db.execute("delete from reader where ref=? and participant=?", (ref, member))
    else:
        require(elapsed >= 5, 409, "TOO_EARLY")
        require(elapsed < 120, 409, "READING_CLOSED")
        correct = (
            b["topic"] == spec["note"]
            and b["basis"] == "NET"
            and mg(b["delta"]) == abs(mg(spec["ship_g"]) - mg(spec["return_g"]))
        )
        stats = st["reading"]
        stats["answered"] += 1
        stats["gross"] += int(b["basis"] == "GROSS")
        stats["correct"] += int(correct)
        stats["used"].append(member)
        info.update(
            correct=correct,
            basis=b["basis"],
            delta=b["delta"],
            topic=b["topic"],
            elapsed_ms=int(elapsed * 1000),
        )
        db.execute(
            "update reader set result=? where ref=? and participant=?", (gate.encode(info), ref, member)
        )
    flow.save(db, st, hist, actor, op, info, False)
    return None


def authorized(st, actor):
    require(st["status"] in flow.PERMIT, 409, "GRANT_REVOKED")
    require(actor == st["requester"], 403, "NOT_REQUESTER")
    flow.current(st)


def grant(db, st, hist, b, actor):
    authorized(st, actor)
    row = flow.item(st["deliver"], b["name"])
    flow.submission(db, st, True)
    token = str(uuid4())
    expires = utc(min(now() + timedelta(seconds=90), datetime.fromisoformat(st["expires_at"])))
    db.execute(
        "insert into permit values(?,?,?,?,?,?)",
        (token, st["id"], st["reference"], actor, row["name"], expires),
    )
    flow.save(db, st, hist, actor, "GRANT", dict(**row, expires_at=expires), False)
    return dict(token=token, expires_at=expires)


def post(env, request, b, kind, fp, result=None):
    cid = b["case_id"]
    op = b.get("action")
    with (
        access(env, request, op not in ("REVOKE", "CORRECT", "RECONCILE", "CANCEL")) as (c, x, _),
        flow.database(env) as db,
    ):
        actor = x.actor
        idem = uuid_text(request.headers.get("idempotency-key", ""))
        prior = db.execute(
            "select fp,response from request where actor=? and idem=?", (actor, idem)
        ).fetchone()
        if prior:
            require(prior["fp"] == fp, 409, "KEY_REUSED")
            response = json.loads(prior["response"])
            # A retry may repeat the original result, never renew an obsolete permission.
            st, _ = fresh(env, c, x, db, cid)
            if kind == "grant":
                authorized(st, actor)
                require(
                    st["revision"] == b["revision"]
                    and datetime.fromisoformat(response["expires_at"]) > now(),
                    409,
                    "GRANT_EXPIRED",
                )
            else:
                require(response.get("revision", b["revision"]) == st["revision"], 409, "STALE_REVISION")
            return response
        st, hist = fresh(
            env, c, x, db, cid, strict=op in ("REQUEST", "APPROVE", "SUBMIT") or kind == "grant"
        )
        require(st["revision"] == b["revision"], 409, "STALE_REVISION")
        reply = None
        if kind == "reading":
            reply = reading(db, st, hist, b, actor)
        elif kind == "grant":
            reply = grant(db, st, hist, b, actor)
        else:
            if op == "BUILD":
                require(st["status"] in flow.STAGES[op], 409, "BAD_STAGE")
                if result is None:
                    return (source.source(env, c, x, cid, True),)
                require(result["stamp"] == source.source(env, c, x, cid)["stamp"], 409, "SOURCE_CHANGED")
            flow.transition(env, db, st, hist, b, actor, result)
        response = reply or flow.view(env, st, hist)
        db.execute("insert into request values(?,?,?,?)", (actor, idem, fp, gate.encode(response)))
        return response


def read_permit(env, request, token, first=False):
    with access(env, request) as (c, x, _), flow.database(env) as db:
        shop_gate(c, "SHOP-A", "write")
        require(not env.pilot_paused, 503, "GATE_CLOSED")
        lease = db.execute("select * from permit where token=? and actor=?", (token, x.actor)).fetchone()
        require(lease, 404, "GRANT_REVOKED")
        require(datetime.fromisoformat(lease["expires"]) > now(), 409, "GRANT_EXPIRED")
        st, hist = fresh(env, c, x, db, lease["id"], strict=first)
        authorized(st, x.actor)
        require(st["reference"] == lease["ref"], 409, "GRANT_REVOKED")
        name = lease["name"]
        if first:
            data = flow.payload(db, st, name)
            lo, hi = bounds(request.headers.get("range"), len(data))
            flow.save(
                db,
                st,
                hist,
                x.actor,
                "DOWNLOAD",
                dict(name=name, start=lo, end=hi, reference=lease["ref"]),
                False,
            )
            return (
                data,
                name,
                lo,
                hi,
                {k: st[k] for k in ("id", "kind", "label", "demo")},
                x.actor,
                lease["ref"],
            )
        return None


def download(env, request, token):
    data, name, lo, hi, case, actor, ref = read_permit(env, request, token, True)

    def stream():
        sent = 0
        try:
            for start in range(lo, hi + 1, 65536):
                try:
                    read_permit(env, request, token)
                except Problem:
                    return
                block = data[start : min(start + 65536, hi + 1)]
                sent += len(block)
                yield block
        finally:
            with flow.database(env) as db:
                st, hist = flow.load(db, case)
                flow.save(
                    db,
                    st,
                    hist,
                    actor,
                    "DOWNLOAD_END",
                    dict(
                        reference=ref,
                        name=name,
                        sent=sent,
                        outcome="DONE" if sent == hi - lo + 1 else "STOPPED",
                    ),
                    False,
                )

    part = request.headers.get("range")
    headers = {
        **HEADERS,
        "Content-Length": str(hi - lo + 1),
        "Accept-Ranges": "bytes",
        "Content-Disposition": "attachment; filename=" + name.split("/")[-1],
    }
    if part:
        headers["Content-Range"] = f"bytes {lo}-{hi}/{len(data)}"
    return StreamingResponse(
        stream(),
        status_code=206 if part else 200,
        media_type=MIME[name.rsplit(".", 1)[-1]],
        headers=headers,
    )


def install(env, key):
    flow.install(env)
    env.appeal_key = key
    env.receiver_key = (
        env.durable_key("receiver") if getattr(env, "persistent", False) else Ed25519PrivateKey.generate()
    )
    render_lock = threading.Lock()

    @env.app.get("/appeal/cases")
    def cases(request: Request):
        with access(env, request) as (c, _, _):
            return dict(cases=source.listing(c), profiles=pack.profiles())

    @env.app.get("/appeal/state")
    def state(request: Request, case_id: str):
        valid_case(case_id)
        with access(env, request) as (c, x, _), flow.database(env) as db:
            return flow.view(env, *fresh(env, c, x, db, case_id, refresh=True))

    @env.app.get("/appeal/report")
    def report(request: Request, case_id: str):
        valid_case(case_id)
        with access(env, request) as (c, x, _), flow.database(env) as db:
            return sign(key, flow.report(env, *fresh(env, c, x, db, case_id, refresh=True)))

    @env.app.get("/appeal/preview")
    def preview(request: Request, case_id: str, revision: int, name: str):
        valid_case(case_id)
        with access(env, request) as (c, x, _), flow.database(env) as db:
            st, _ = fresh(env, c, x, db, case_id, strict=True)
            require(st["revision"] == revision, 409, "STALE_REVISION")
            require(st["preview"], 409, "GRANT_REVOKED")
            data = flow.artifact(db, st["reference"], flow.item(st["files"], name))
            return Response(data, media_type=MIME[name.rsplit(".", 1)[-1]], headers=HEADERS)

    @env.app.post("/appeal/actions")
    def command(request: Request, b: dict):
        fp = validate(b, "actions")
        if b["action"] != "BUILD":
            return post(env, request, b, "actions", fp)
        with render_lock:
            trial = post(env, request, b, "actions", fp)
            if not isinstance(trial, tuple):
                return trial
            rendered = source.prepare(trial[0], {k: b[k] for k in flow.DEFAULT})
            result = flow.prepare_build(env, b, rendered, b["revision"] + 1)
            return post(env, request, b, "actions", fp, result)

    @env.app.post("/appeal/reading")
    def quiz(request: Request, b: dict):
        return post(env, request, b, "reading", validate(b, "reading"))

    @env.app.post("/appeal/grant")
    def permit(request: Request, b: dict):
        return post(env, request, b, "grant", validate(b, "grant"))

    @env.app.get("/appeal/download/{token}")
    def retrieve(request: Request, token: str):
        return download(env, request, uuid_text(token))

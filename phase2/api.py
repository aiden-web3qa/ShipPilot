"""The local service exposes lane-specific endpoints and never changes the first phase decision."""

import asyncio
import base64
from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

import psycopg
from fastapi import Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response
from PIL import Image
from psycopg.types.json import Jsonb
from starlette.concurrency import run_in_threadpool

from core import audit, cases, uow
from core.common import Problem, decode, digest, require, utc
from core.evidence.register import uuid_text
from core.grants import gate
from core.identity import scopes
from phase2 import jobs, ocr, relations, vision

DIR = Path(__file__).resolve().parents[1]
API = "/v2/returns/{rid}/assist"
ALL = jobs.PHOTO_ROLES
STAFF = ("REVIEWER", "SUPERVISOR")
LEADS = ("SUPERVISOR",)


def base(rid):
    return "/v2/returns/" + quote(rid, safe="") + "/assist"


def recent(c, rid):
    return c.execute("select coalesce(max(seq),0) n from p2_change where return_id=%s", (rid,)).fetchone()[
        "n"
    ]


def shape(c, r, t, history=False):
    value = t["result"]
    if t["kind"] == "COMPARE" and not history:
        value = vision.visible(c, r["tenant_id"], r["shop_id"], r["return_id"], value)
    data = {
        k: t[k]
        for k in (
            "kind",
            "input_version",
            "status",
            "reason",
            "revision",
            "model_version",
            "case_version",
            "round_no",
            "source_hash",
            "attempts",
        )
    }
    data.update(
        task_id=str(t["task_id"]),
        inspect_id=str(t["task_id"]),
        accepted_at=utc(t["accepted_at"]),
        # The immutable original deadline remains available for audit only.
        deadline_at=utc(t["deadline_at"])
        if t["deadline_at"] and t["reason"] != "COMPONENT_ISOLATED"
        else None,
        elapsed_ms=round((t["decided_at"] - t["accepted_at"]).total_seconds() * 1000, 3)
        if t["decided_at"]
        else None,
    )
    if not history:
        data.update(
            result=value,
            manual=t["manual"],
            source=t["source_meta"],
            picture=base(r["return_id"]) + "/photos/" + str(t["task_id"]),
            status_url=base(r["return_id"]),
        )
    return data


def image_in(body):
    demo = body.get("demo")
    require(("demo" in body) != ("image" in body), 422, "ONE_PHOTO")
    require(
        isinstance(demo, str) if "demo" in body else isinstance(body.get("image"), str), 422, "ONE_PHOTO"
    )
    if demo:
        if body["kind"] == "COMPARE":
            require(demo == "product", 422, "BAD_DEMO")
            return vision.demo_photo()
        require(
            demo in ("match", "mismatch", "uncertain", "blur", "glare", "leading", "flipped"),
            422,
            "BAD_DEMO",
        )
        return ocr.demo_photo(demo)
    try:
        raw = base64.b64decode(body["image"], validate=True)
        require(0 < len(raw) <= 4194304, 422, "SIZE")
        with Image.open(BytesIO(raw)) as im:
            require(im.format == "JPEG" and im.width * im.height <= 10000000, 422, "JPEG_ONLY")
            im.load()
        return raw
    except (KeyError, ValueError, TypeError, OSError, Image.DecompressionBombError) as exc:
        raise Problem(422, "INVALID_PHOTO") from exc


def validate_body(b):
    require(
        set(b) <= {"kind", "previous", "case_version", "image", "demo", "box", "reference_seal"},
        422,
        "FIELDS",
    )
    require(
        b.get("kind") in ("OCR", "COMPARE")
        and type(b.get("previous")) is int
        and type(b.get("case_version")) is int,
        422,
        "INPUT_VERSION",
    )
    require(
        ("box" not in b or b["kind"] == "COMPARE") and ("reference_seal" not in b or b["kind"] == "OCR"),
        422,
        "FIELDS",
    )
    if "box" in b:
        v = b["box"]
        require(
            isinstance(v, list)
            and len(v) == 4
            and all(type(n) in (int, float) for n in v)
            and 0 <= v[0] < v[2] <= 1
            and 0 <= v[1] < v[3] <= 1,
            422,
            "CROP",
        )
    if b.get("reference_seal") is not None:
        require(text(b.get("reference_seal"), 64), 422, "SEAL")


def text(v, n=160):
    return isinstance(v, str) and 0 < len(v.strip()) <= n and all(ord(k) >= 32 for k in v)


def can_review(c, x, r):
    return any(row["shop_id"] == r["shop_id"] and row["role_code"] in STAFF for row in scopes(c, x, ALL))


def accept(c, x, r, b, idem, engine):
    validate_body(b)
    fingerprint = digest([r["return_id"], b])
    c.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))", ("p2:" + x.actor + idem,))
    old = c.execute(
        "select task_id,body_hash from p2_task where actor_id=%s and idem=%s", (x.actor, idem)
    ).fetchone()
    if old:
        require(old["body_hash"] == fingerprint, 409, "IDEMPOTENCY_REUSE")
        t = jobs.adjudicate(c, r, old["task_id"])
        return shape(c, r, t, not jobs.current(c, r, t) or not can_review(c, x, r))
    cases.current(r, b)
    require(
        r["kind"] == "RETURN_REFUND" and r["status"] not in ("CLOSED", "CANCELLED", "DECIDED"),
        409,
        "NO_PHYSICAL_CASE",
    )
    raw = image_in(b)
    ref = b.get("reference_seal")
    meta = dict(
        tracking=r["expected_tracking"],
        seal=ref,
        tracking_version=r["version"],
        seal_source="人工抄录发货封签" if ref else "未提供发货封签",
        box=b.get("box"),
        source="合成相片" if b.get("demo") else "移动补拍",
        submitted_by=x.actor,
    )
    if b["kind"] == "COMPARE":
        for key in ("tracking", "tracking_version", "seal", "seal_source"):
            meta.pop(key)
        meta["space_id"] = vision.SPACE
    t = jobs.create(
        c,
        x,
        r,
        idem,
        fingerprint,
        b["kind"],
        raw,
        sha256(raw).hexdigest(),
        meta,
        b["previous"],
        engine.enabled,
        engine.limit[b["kind"]],
        isolated=engine.isolated(),
    )
    return shape(c, r, t, not can_review(c, x, r))


def snapshot(c, x, r, engine):
    rid = r["return_id"]
    restricted = not can_review(c, x, r)
    result = dict(
        OCR=None,
        COMPARE=None,
        history=[],
        case_version=r["version"],
        return_id=rid,
        invalidations=c.execute(
            "select count(*) n from p2_comparison where shop_id=%s and return_id=%s and invalidated_at is not null",
            (r["shop_id"], rid),
        ).fetchone()["n"],
        enabled=engine.enabled and not engine.isolated(),
        queue=engine.mode,
        paused=engine.paused or engine.isolated(),
    )
    for a in c.execute(
        "select task_id from p2_task where return_id=%s order by accepted_at desc,task_id", (rid,)
    ).fetchall():
        t = jobs.adjudicate(c, r, a["task_id"])
        k = t["kind"]
        if not result[k] and jobs.current(c, r, t):
            result[k] = shape(c, r, t, restricted)
        else:
            result["history"].append(shape(c, r, t, True))
    result.update(seq=recent(c, rid), server_time=utc(jobs.clock(c)))
    return result


def changes(c, r, after):
    hi = recent(c, r["return_id"])
    require(0 <= after <= hi and hi - after <= 100, 410, "RELOAD")
    events = c.execute(
        "select seq,task_id,revision from p2_change where return_id=%s and seq>%s and seq<=%s order by seq",
        (r["return_id"], after, hi),
    ).fetchall()
    require(len(events) == hi - after, 410, "RELOAD")
    return dict(
        return_id=r["return_id"],
        seq=hi,
        events=[dict(task_id=str(i["task_id"]), revision=i["revision"], seq=i["seq"]) for i in events],
        case_version=r["version"],
    )


def correct(c, x, r, b, idem):
    require(type(b.get("revision")) is int and b["revision"] > 0, 422, "REVISION")
    tid = uuid_text(str(b.get("task_id")))
    require(jobs.get_task(c, tid)["return_id"] == r["return_id"], 404, "NOT_VISIBLE")
    row = jobs.adjudicate(c, r, tid)
    require(row["return_id"] == r["return_id"] and row["kind"] == "OCR", 404, "NOT_VISIBLE")
    require(jobs.current(c, r, row), 409, "PHOTO_CHANGED")
    if command(c, x, r, "confirm", idem, b):
        return shape(c, r, row)
    require(row["revision"] == b.get("revision") and not row["manual"], 409, "REVIEW_CHANGED")
    require(
        text(b.get("reason")) and all(text(b.get(k), 64) for k in ("tracking", "seal")),
        422,
        "MANUAL_FIELDS",
    )
    manual = {k: b[k] for k in ("tracking", "seal", "reason")}
    manual.update(actor=x.actor, at=utc(jobs.clock(c)))
    t = c.execute(
        """update p2_task set manual=%s,revision=revision+1,
      decided_at=case when status='PENDING' then clock_timestamp() else decided_at end,
      reason=case when status='PENDING' then 'MANUAL_FIRST' else reason end,
      status=case when status='PENDING' then 'MANUAL' else status end where task_id=%s returning *""",
        (Jsonb(manual), row["task_id"]),
    ).fetchone()
    jobs.event(c, x, t, "CONFIRM")
    return shape(c, r, jobs.get_task(c, t["task_id"]))


def command(c, x, r, op, idem, b):
    sig = digest([op, r["return_id"], b])
    got = c.execute(
        "insert into p2_op values(%s,%s,%s,%s) on conflict do nothing returning hash",
        (x.tenant, x.actor, idem, sig),
    ).fetchone()
    if got:
        return False
    require(
        c.execute("select hash from p2_op where actor_id=%s and idem=%s", (x.actor, idem)).fetchone()[
            "hash"
        ]
        == sig,
        409,
        "IDEMPOTENCY_REUSE",
    )
    return True


def install(env):
    if not getattr(env, "persistent", False):
        with psycopg.connect(env.owner) as c:
            for file in ("p2_tasks", "p2_relations", "p2_vision"):
                c.execute((DIR / "db/pg" / (file + ".sql")).read_text("utf8"))
    env.assist = jobs.Engine(env)
    engine = env.assist
    app = env.app
    app.state.second = True
    db = app.state.db

    @app.exception_handler(Problem)
    async def reject(request: Request, exc: Problem):
        return JSONResponse(
            {"code": exc.code, "request_id": getattr(request.state, "request_id", None)},
            status_code=exc.status,
        )

    @contextmanager
    def scope(req, rid, roles=ALL, mutation=False, lock=True, vector=False):
        trace = str(uuid4())
        req.state.request_id = trace
        x = env.deps.identity.verify(req, trace)
        try:
            require(x.tenant == engine.tenant, 404, "NOT_VISIBLE")
            require(req.headers.get("x-contract-version") == "1.1", 422, "CONTRACT_VERSION")
            idem = uuid_text(req.headers.get("idempotency-key", "")) if mutation else ""
            with db.transaction(x.tenant) as c:
                shops = cases.shops(c, x, roles)
                if vector:
                    pre = cases.case(c, rid, shops, False)
                    vision.lock_scope(c, x.tenant, pre["shop_id"])
                r = cases.case(c, rid, shops, lock)
                gate(c, r["shop_id"], "read")
                if mutation:
                    gate(c, r["shop_id"], "write")
                yield c, x, r, idem
        except Problem as e:
            if e.status in (403, 404):
                uow.denied(db, x, e.code)
            raise

    async def body(req):
        chunks = bytearray()
        async for block in req.stream():
            require(len(chunks) + len(block) <= 5700000, 413, "LIMIT")
            chunks.extend(block)
        data = decode(bytes(chunks))
        require(isinstance(data, dict), 422, "OBJECT")
        return data

    @app.get(API)
    def summary(request: Request, rid: str):
        with scope(request, rid) as (c, x, r, _):
            from pilot.switch_policy import suspended

            result = snapshot(c, x, r, engine)
            result["paused"] = result["paused"] or suspended(env, "assist")
            if hasattr(env, "fault_signal"):
                result["graph_enabled"] = engine.enabled and not suspended(env, "assist")
            return result

    @app.get(API + "/events")
    def events(request: Request, rid: str, after: int = 0):
        with scope(request, rid, lock=False) as (c, x, r, _):
            return changes(c, r, after)

    @app.post(API + "/photos", status_code=202)
    async def photograph(request: Request, rid: str):
        data = await body(request)

        def process():
            with scope(request, rid, mutation=True) as (c, x, r, idem):
                result = accept(c, x, r, data, idem, engine)
            return JSONResponse(
                result, status_code=202, headers={"Location": base(rid), "X-Request-ID": x.request_id}
            )

        return await run_in_threadpool(process)

    @app.get(API + "/photos/{tid}")
    def original(request: Request, rid: str, tid: str):
        with scope(request, rid, STAFF) as (c, x, r, _):
            t = jobs.get_task(c, uuid_text(tid))
            require(t["return_id"] == rid, 404, "NOT_VISIBLE")
            require(jobs.current(c, r, t), 409, "OLD_PHOTO")
            raw = bytes(t["source_image"])
            require(sha256(raw).hexdigest() == t["source_hash"], 503, "SOURCE_CHANGED")
            audit.append(c, x, "P2_READ", tid, dict(version=t["input_version"]))
            return Response(raw, media_type="image/jpeg", headers={"X-Request-ID": x.request_id})

    @app.get(API + "/history/{tid}")
    def history(request: Request, rid: str, tid: str):
        with scope(request, rid, LEADS) as (c, x, r, _):
            t = jobs.get_task(c, uuid_text(tid))
            require(t["return_id"] == rid, 404, "NOT_VISIBLE")
            a = c.execute("select outcome,payload from p2_attempt where task_id=%s", (tid,)).fetchone()
            if a and t["kind"] == "COMPARE":
                a["payload"] = vision.visible(c, x.tenant, r["shop_id"], rid, a["payload"])
            audit.append(c, x, "P2_HISTORY", tid, {"purpose": "manual-recheck"})
            return dict(record=shape(c, r, t, True), analysis=a, manual=t["manual"])

    @app.post(API + "/confirm")
    def confirm(request: Request, rid: str, data: dict):
        with scope(request, rid, STAFF, True) as (c, x, r, idem):
            return correct(c, x, r, data, idem)

    @app.get(API + "/graph")
    def graph(request: Request, rid: str):
        from pilot.fault_runtime import blocked, signal
        from pilot.switch_policy import suspended

        with scope(request, rid, STAFF, lock=False) as (c, x, r, _):
            require(not suspended(env, "assist"), 409, "SWITCH_PAUSED")
            require(engine.enabled, 503, "ANALYSIS_OFFLINE")
            provider = getattr(env, "graph_provider", relations)
            failed = False
            if blocked(env, "graph"):
                value = dict(relations.query(c, x.tenant, r["shop_id"], rid), provider="networkx")
            elif hasattr(env, "fault_signal"):
                # A failed projection must not poison the read transaction.
                try:
                    with c.transaction():
                        value = provider.query(c, x.tenant, r["shop_id"], rid)
                    failed = bool(value.pop("_projection_failed", False))
                except (psycopg.Error, RuntimeError, TimeoutError, ValueError, LookupError, OSError):
                    value = dict(relations.query(c, x.tenant, r["shop_id"], rid), provider="networkx")
                    failed = True
            else:
                value = provider.query(c, x.tenant, r["shop_id"], rid)
            audit.append(c, x, "P2_GRAPH", rid, dict(generation=value["generation"]))
        if failed:
            signal(env, "graph")
        return value

    @app.post(API + "/graph")
    def correct_graph(request: Request, rid: str, data: dict):
        with scope(request, rid, LEADS, True) as (c, x, r, idem):
            require(engine.enabled, 503, "ANALYSIS_OFFLINE")
            require(
                data.get("action") in ("PUBLIC", "WRONG", "BATCH")
                and text(data.get("node_id"))
                and text(data.get("reason")),
                422,
                "BAD_CORRECTION",
            )
            if command(c, x, r, "graph", idem, data):
                return relations.query(c, x.tenant, r["shop_id"], rid)
            value = relations.correct(
                c, x.tenant, r["shop_id"], rid, data["node_id"], data["action"], data["reason"]
            )
            audit.append(
                c, x, "P2_GRAPH_FIX", rid, dict(action=data["action"], generation=value["generation"])
            )
            return value

    @app.post(API + "/withdraw")
    def withdraw(request: Request, rid: str, data: dict):
        with scope(request, rid, LEADS, True, vector=True) as (c, x, r, idem):
            sid = data.get("sample_id")
            require(text(sid, 60) and text(data.get("reason")), 422, "BAD_WITHDRAWAL")
            if not command(c, x, r, "withdraw", idem, data):
                vision.withdraw(c, x.tenant, r["shop_id"], rid, sid)
                audit.append(
                    c, x, "P2_SOURCE_WITHDRAWN", rid, dict(sample=sid, reason=digest(data["reason"]))
                )
            return dict(sample_id=sid, withdrawn=True)

    @app.websocket(API + "/live")
    async def live(ws: WebSocket, rid: str):
        from starlette.requests import Request as HttpRequest

        server = ws.scope["server"]
        origin = f"http://127.0.0.1:{server[1]}"
        if ws.headers.get("origin") != origin or ws.headers.get("host") != origin[7:]:
            await ws.close(code=1008)
            return
        await ws.accept()
        try:
            data = await asyncio.wait_for(ws.receive_json(), 4)
            token = data.get("authorization")
            require(text(token, 3000), 403, "AUTH")
            fake = HttpRequest(
                {
                    "type": "http",
                    "headers": [(b"authorization", token.encode("ascii")), (b"x-contract-version", b"1.1")],
                }
            )
            position = int(data.get("after", 0))
            version = -1
            while True:

                def fetch(after):
                    with scope(fake, rid, lock=False) as (c, x, r, _):
                        return changes(c, r, after)

                msg = await run_in_threadpool(fetch, position)
                if msg["events"] or version != msg["case_version"]:
                    await ws.send_json(msg)
                    position = msg["seq"]
                    version = msg["case_version"]
                try:
                    if await asyncio.wait_for(ws.receive_text(), 0.45) != "ping":
                        break
                except TimeoutError:
                    pass
        except (WebSocketDisconnect, RuntimeError):
            return
        except (TimeoutError, ValueError, TypeError, AttributeError, Problem) as exc:
            await ws.close(code=4410 if isinstance(exc, Problem) and exc.status == 410 else 4403)

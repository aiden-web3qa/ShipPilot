import logging
from contextlib import asynccontextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Callable
from uuid import UUID, uuid4

import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout
from starlette.concurrency import run_in_threadpool

from core import identity, orders, shifts, storage, uow, weight, workflow
from core.common import SPECS, Problem, decode, now, require, validate
from core.db import DB
from core.evidence import register
from core.returns import open as returns

log = logging.getLogger("ship.api")


@dataclass(frozen=True)
class Settings:
    environment: str
    dsn: str
    max_offline: int = 7200
    ticket_key_id: str = "shift-1"


@dataclass
class Dependencies:
    identity: Any
    signer: Any
    device_tenants: dict[str, str]
    local: Any = None
    clock: Callable = now
    storage: Any = None
    exports: Any = None


def contract():
    paths = [
        "/v1/evidence",
        "/v1/evidence/{id}",
        "/v1/uploads",
        "/v1/uploads/{id}",
        "/v1/uploads/{id}/parts",
        "/v1/uploads/{id}/complete",
        "/v1/weights/check",
        "/v1/returns",
        "/v1/returns/{id}",
        "/v1/returns/{id}/settlements",
        "/v1/orders/events",
        "/v1/parcels/lookup",
        "/v1/shifts",
        "/v1/shifts/{ticket_id}",
        "/edge/v1/station",
        "/edge/v1/scans",
        "/edge/v1/scans/{scan_id}/accept",
        "/edge/v1/sessions/{session_id}/commands",
        "/edge/v1/sessions/{session_id}",
    ]
    paths.extend(workflow.PATHS)
    paths.append("/v1/downloads/{id}")
    doc: dict[str, Any] = {
        "openapi": "3.1.0",
        "info": {"title": "发货留证 · 基础服务", "version": "1.1.0-d30"},
        "paths": {},
        "components": {"schemas": {}, "securitySchemes": {}},
    }
    import json
    import re

    for src in SPECS:
        doc["components"]["securitySchemes"].update(src["components"]["securitySchemes"])
        for path, item in src["paths"].items():
            if path not in paths:
                continue
            row = deepcopy(item)
            for op in row.values():
                if "security" not in op and src.get("security"):
                    op["security"] = src["security"]
            doc["paths"][path] = row
            todo = [row]
            while todo:
                for name in re.findall("#/components/schemas/([A-Za-z0-9_]+)", json.dumps(todo.pop())):
                    if name not in doc["components"]["schemas"]:
                        model = src["components"]["schemas"][name]
                        doc["components"]["schemas"][name] = model
                        todo.append(model)
    return doc


def create_app(settings: Settings, deps: Dependencies):
    if (
        settings.environment not in {"lab", "integration", "production"}
        or not 0 < settings.max_offline <= 86400
    ):
        raise ValueError("configuration")
    if settings.environment != "lab":
        if type(deps.identity) is not identity.Identity or deps.clock is not now or deps.local is not None:
            raise ValueError("no simulation or embedded station on remote server")
        if not deps.device_tenants or not deps.signer:
            raise ValueError("missing identity providers")
    db = DB(settings.dsn)

    @asynccontextmanager
    async def lifespan(application):
        await run_in_threadpool(db.open)
        try:
            yield
        finally:
            await run_in_threadpool(db.pool.close)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.db = db

    @app.get("/openapi.json")
    def schema():
        doc = contract()
        if deps.local is None:
            doc["paths"] = {k: v for k, v in doc["paths"].items() if not k.startswith("/edge/")}
        return doc

    @app.get("/livez")
    def live():
        return {"alive": True, "environment": settings.environment}

    @app.get("/readyz")
    def ready():
        try:
            with db.pool.connection() as c, c.transaction():
                from ops.gates import readiness

                stats = readiness(c, deps)
            return {"ready": True, "scope": "D01-D30", "queue": stats}
        except (psycopg.Error, PoolTimeout, Problem):
            return JSONResponse({"ready": False}, 503)

    def dispatch(request, op, body, code, ticket_id=None):
        rid = str(uuid4())
        ctx = None

        def error(e):
            return JSONResponse(
                dict(
                    code=e.code,
                    message=e.code,
                    field=e.field,
                    request_id=rid,
                    retryable=e.status == 503,
                    current_version=e.version,
                ),
                e.status,
                headers={"X-Request-Id": rid, "Cache-Control": "no-store"},
            )

        try:
            ctx = deps.identity.verify(request, rid, op == "recheckShift")
            if not ctx.tenant and ctx.cert:
                ctx.tenant = deps.device_tenants.get(ctx.cert, "")
            require(ctx.tenant, 403, "DEVICE_DENIED")
            require(request.headers.get("x-contract-version") == "1.1", 422, "CONTRACT_VERSION")
            if op in ("readAuthorized", "readPreview"):
                from core.evidence.register import uuid_text
                from gateway.stream import respond

                uuid_text(ticket_id)
                return respond(db, deps, ctx, request, ticket_id, op == "readPreview")
            if op in workflow.OPERATIONS:
                result = workflow.dispatch(db, deps, ctx, request, body, op, ticket_id, code)
            elif op in ("getEvidence", "evidencePage", "readUpload"):
                from core import audit

                with db.transaction(ctx.tenant) as c:
                    if op == "readUpload":
                        result = storage.read(c, ctx, ticket_id, request.query_params.get("cursor"))
                        validate("Upload", result)
                    else:
                        result = register.read(c, ctx, request.query_params, ticket_id)
                        validate("EvidenceStatus" if ticket_id else "EvidencePage", result)
                    audit.append(c, ctx, "VIEW_" + op, ticket_id or "page", {})
            elif op in ("getReturn", "returnQueue"):
                from core import audit

                with db.transaction(ctx.tenant) as c:
                    result = returns.read(c, ctx, request.query_params, ticket_id)
                    validate("ReturnCase" if ticket_id is not None else "Cases", result)
                    audit.append(c, ctx, "RETURN_VIEW", ticket_id or "queue", {})
            elif op in ("readStation", "recheckShift"):
                with db.transaction(ctx.tenant) as c:
                    if op == "readStation":
                        station, _ = identity.station_auth(c, ctx, {})
                        active = c.execute(
                            """select ticket_id from shift_ticket where station_id=%s and actor_id=%s
                              and revoked_at is null and expires_at>clock_timestamp() and boot_id=%s order by not_before desc limit 1""",
                            (station["station_id"], ctx.actor, deps.local.boot),
                        ).fetchone()
                        result = deps.local.read(
                            ctx, station["station_id"], True, str(active["ticket_id"]) if active else None
                        )
                    else:
                        try:
                            tid = str(UUID(ticket_id))
                        except ValueError as e:
                            raise Problem(422, "INVALID_TICKET_ID") from e
                        result = shifts.recheck(c, ctx, tid, deps.clock)
                        if deps.local:
                            deps.local.sync(ctx, result)
                    validate(op + "Result", result)
            else:
                idem = request.headers.get("idempotency-key", "")
                require(0 < len(idem.strip()) <= 128, 422, "IDEMPOTENCY_KEY")
                require(len(body) <= 2_000_000, 413, "BODY_LIMIT")
                data = decode(body)
                defs = {
                    "openReturn": ("ReturnRequest", "ReturnCase", returns.allowed, returns.apply, None),
                    "checkWeight": ("Weight", "WeightResult", weight.authorize, weight.apply, None),
                    "applySettlement": ("Settlement", "ReturnCase", returns.allowed, returns.apply, None),
                    "pushOrder": ("OrderEvent", "OrderAck", orders.authorize, orders.apply, None),
                    "lookupParcel": (
                        "lookupParcelBody",
                        "lookupParcelResult",
                        orders.lookup_scope,
                        orders.lookup,
                        orders.repeat_lookup,
                    ),
                    "issueShift": (
                        "issueShiftBody",
                        "issueShiftResult",
                        identity.station_auth,
                        None,
                        shifts.restore,
                    ),
                }
                defs.update(
                    registerEvidence=(
                        "RegisterEvidence",
                        "EvidenceStatus",
                        register.allowed,
                        register.apply,
                        lambda c, x, b, a, p: register.apply(c, x, b, a).data,
                    ),
                    startUpload=(
                        "StartUpload",
                        "Upload",
                        storage.access,
                        storage.start,
                        lambda c, x, b, a, p: storage.read(c, x, p["upload_id"], None),
                    ),
                )
                if op in ("authorizePart", "finishUpload"):
                    require(deps.storage, 503, "STORAGE_UNAVAILABLE")
                    defs.update(
                        authorizePart=(
                            "AuthorizePart",
                            "PartGrant",
                            storage.access,
                            deps.storage.grant,
                            lambda c, x, b, a, p: deps.storage.grant(c, x, b, a).data,
                        ),
                        finishUpload=(
                            "FinishUpload",
                            "Upload",
                            storage.access,
                            deps.storage.merge,
                            lambda c, x, b, a, p: storage.read(c, x, b["upload_id"], None),
                        ),
                    )
                input_type, output, auth, apply, restore = defs[op]
                validate(input_type, data)
                if op in ("authorizePart", "finishUpload"):
                    data["upload_id"] = ticket_id
                if op == "applySettlement":
                    data["return_id"] = ticket_id
                with deps.local.lock if op == "issueShift" and deps.local else nullcontext():
                    if op == "issueShift" and deps.local:
                        require(data["boot_id"] == deps.local.boot, 409, "BOOT_CHANGED")
                    if op == "issueShift":
                        apply = shifts.issue(settings, deps, db, ctx, data, idem)
                    result = uow.execute(db, ctx, op, idem, data, output, code, auth, apply, restore)
                    if op == "issueShift" and deps.local:
                        deps.local.remember(ctx, result, data["boot_id"])
            return JSONResponse(result, code, headers={"X-Request-Id": rid, "Cache-Control": "no-store"})
        except Problem as e:
            if op == "readStation" and ctx and ctx.cert and e.status == 403 and deps.local:
                deps.local.deny(ctx)
            if ctx and ctx.tenant and e.status in (403, 404, 409, 410, 416, 503):
                try:
                    uow.denied(db, ctx, e.code)
                except (psycopg.Error, PoolTimeout):
                    log.error("denial audit unavailable request=%s", rid)
                    return error(Problem(503, "AUDIT_UNAVAILABLE"))
            return error(e)
        except (psycopg.Error, PoolTimeout) as e:
            log.error("request=%s op=%s db=%s", rid, op, getattr(e, "sqlstate", None))
            return error(Problem(503, "SERVICE_UNAVAILABLE"))

    def route(path, name, code):
        async def handler(request: Request):
            return await run_in_threadpool(dispatch, request, name, await request.body(), code)

        app.add_api_route(path, handler, methods=["POST"], operation_id=name)

    workflow.mount(app, dispatch)

    @app.get("/v1/downloads/{id}", operation_id="readAuthorized")
    def download(request: Request, id: str):
        return dispatch(request, "readAuthorized", b"", 200, id)

    @app.get("/v1/exports/{id}/preview")
    def preview(request: Request, id: str):
        return dispatch(request, "readPreview", b"", 200, id)

    route("/v1/evidence", "registerEvidence", 201)
    route("/v1/uploads", "startUpload", 201)

    @app.get("/v1/evidence")
    def evidence_page(request: Request):
        return dispatch(request, "evidencePage", None, 200)

    @app.get("/v1/evidence/{id}")
    def evidence_status(request: Request, id: str):
        return dispatch(request, "getEvidence", None, 200, id)

    @app.get("/v1/uploads/{id}")
    def upload_status(request: Request, id: str):
        return dispatch(request, "readUpload", None, 200, id)

    @app.post("/v1/uploads/{id}/parts")
    async def grant(request: Request, id: str):
        return await run_in_threadpool(dispatch, request, "authorizePart", await request.body(), 200, id)

    @app.post("/v1/uploads/{id}/complete")
    async def complete(request: Request, id: str):
        return await run_in_threadpool(dispatch, request, "finishUpload", await request.body(), 202, id)

    if settings.environment == "lab" and deps.storage:
        deps.storage.mount(app, db)
    route("/v1/weights/check", "checkWeight", 200)
    route("/v1/returns", "openReturn", 201)

    @app.get("/v1/returns")
    def queue(request: Request):
        return dispatch(request, "returnQueue", None, 200)

    @app.get("/v1/returns/{id}")
    def detail(request: Request, id: str):
        return dispatch(request, "getReturn", None, 200, id)

    @app.post("/v1/returns/{id}/settlements")
    async def settle(request: Request, id: str):
        return await run_in_threadpool(dispatch, request, "applySettlement", await request.body(), 200, id)

    route("/v1/orders/events", "pushOrder", 200)
    route("/v1/parcels/lookup", "lookupParcel", 200)
    route("/v1/shifts", "issueShift", 201)

    @app.get("/v1/shifts/{ticket_id}")
    def check(request: Request, ticket_id: str):
        return dispatch(request, "recheckShift", None, 200, ticket_id)

    if deps.local:

        @app.get("/edge/v1/station")
        def station(request: Request):
            return dispatch(request, "readStation", None, 200)

    return app

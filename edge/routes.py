import sqlite3
from uuid import uuid4

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from core.common import Problem, decode, require, validate
from edge.commands import execute, session
from edge.media.capture import tick


def install(app, sv, identity):
    def dispatch(req, op, target, body, t0):
        rid = str(uuid4())
        try:
            actor, station, paired = identity(req)
            require(req.headers.get("x-contract-version") == "1.1", 422, "CONTRACT_VERSION")
            if op == "readSession":
                data = session(sv.local.path, station, target, actor)
                validate(op + "Result", data)
                code = 200
            else:
                require(len(body) < 32768, 413, "BODY_TOO_LARGE")
                b = decode(body)
                validate(op + "Body", b)
                require(req.headers.get("idempotency-key") == b["command_id"], 422, "COMMAND_KEY")
                data = execute(sv, station, actor, paired, op, target, b, t0)
                code = 202
        except (Problem, sqlite3.Error, OSError) as exc:
            e = exc if isinstance(exc, Problem) else Problem(503, "LOCAL_UNAVAILABLE")
            code = e.status
            data = dict(
                code=e.code,
                message=e.code,
                request_id=rid,
                retryable=code == 503,
                field=e.field,
                current_version=e.version,
            )
        return JSONResponse(data, code, headers={"X-Request-Id": rid, "Cache-Control": "no-store"})

    async def handle(request, op, target=None):
        body = await request.body()
        return await run_in_threadpool(dispatch, request, op, target, body, tick())

    @app.post("/edge/v1/scans")
    async def scan(request: Request):
        return await handle(request, "submitScan")

    @app.post("/edge/v1/scans/{scan_id}/accept")
    async def accept(request: Request, scan_id: str):
        return await handle(request, "acceptWaiting", scan_id)

    @app.post("/edge/v1/sessions/{session_id}/commands")
    async def cmd(request: Request, session_id: str):
        return await handle(request, "sessionCommand", session_id)

    @app.get("/edge/v1/sessions/{session_id}")
    async def read(request: Request, session_id: str):
        return await handle(request, "readSession", session_id)

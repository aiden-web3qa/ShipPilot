"""Loopback utilities. These routes are attached only by the lab entry point."""

import secrets
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from core.audit import audit_rows
from edge.db import connect
from edge.pilot import config, evaluate, walkthrough
from lab.replay import Tape
from worker.anchor import anchor_once, run_pending


def attach(env):
    app = env.app

    def check(request):
        server = request.scope.get("server")
        if (
            not server
            or server[0] != "127.0.0.1"
            or request.headers.get("host") != f"127.0.0.1:{server[1]}"
            or (request.headers.get("origin") not in (None, f"http://127.0.0.1:{server[1]}"))
            or not secrets.compare_digest(
                request.headers.get("x-lab-key", "").encode(), env.session.encode()
            )
        ):
            raise HTTPException(403, "LOCAL_SESSION_REQUIRED")

    from lab.ops import attach as attach_ops

    attach_ops(env, check)
    from lab.station import attach_station

    attach_station(env, check)
    from lab.delivery import attach as delivery

    delivery(env, check)
    from lab.desk import attach as desk

    desk(env, check)
    if env.second:
        from phase2.api import install

        install(env)

        @app.post("/lab/assist")
        def controls(request: Request, data: dict):
            check(request)
            engine = env.assist
            action = data.get("action")
            if action not in ("pause", "resume", "manual") or (
                action == "resume" and engine.mode == "unavailable"
            ):
                raise HTTPException(409, "UNAVAILABLE")
            engine.paused = action != "resume"
            if action != "pause":
                engine.enabled = action == "resume"
            return dict(enabled=engine.enabled, paused=engine.paused)

    if env.third:
        from phase3 import install as attach_third

        attach_third(env)

        @app.post("/lab/evaluation-access")
        def evaluation(request: Request, data: dict):
            check(request)
            if data != {"role": "EVALUATOR"}:
                raise HTTPException(403, "LAB_ROLE_REQUIRED")
            return env.headers("evaluator")

    if env.pilot:
        from pilot.api import install as install_pilot

        install_pilot(env)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith(("/v2/", "/v3/", "/pilot/")) and getattr(
            request.state, "request_id", None
        ):
            response.headers["X-Request-ID"] = request.state.request_id
        response.headers.update(
            {
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; img-src 'self' data: blob:; media-src 'self' blob:; object-src 'none'; base-uri 'none'",
                "Cache-Control": "no-store",
                "X-Frame-Options": "DENY",
            }
        )
        return response

    @app.get("/identity/status")
    def mode():
        return {"secure": False}

    @app.get("/lab/state")
    def state(request: Request):
        check(request)
        tape = Tape()
        with connect(env.edge) as c:
            ver = c.execute("pragma user_version").fetchone()[0]
        rows = audit_rows(env.dsns["inspector"], "DEMO")
        with app.state.db.transaction("DEMO") as db:
            pg = db.execute(
                "select current_setting('server_version') as ver, count(*) as orders from sale_order"
            ).fetchone()
        return JSONResponse(
            dict(
                phase2=env.second,
                phase3=env.third,
                pilot=env.pilot,
                sites=config()["stations"],
                sample=tape.steps[0]["body"],
                tape=tape.steps,
                shift={s: env.shift_body(s) for s in config()["stations"]},
                auth={
                    **({"inspector": env.headers("inspector")} if env.third else {}),
                    "source": env.headers("adapter"),
                    "reviewer": env.headers("reviewer"),
                    "lead": env.headers("lead"),
                    "both": env.headers("both"),
                    "appeal": env.headers("appeal"),
                    "reviewerB": env.headers("reviewerB"),
                    "ST-03": env.headers("picker", None, "ST-03"),
                    "RC-02": env.headers("receiver", None, "RC-02"),
                },
                pg=pg["ver"],
                edge=ver,
                orders=pg["orders"],
                audit=len(rows),
                recent=[
                    {"seq": r["chain_seq"], "action": r["action"], "actor": r["actor_id"]}
                    for r in rows[-5:][::-1]
                ],
            )
        )

    @app.get("/lab/walk")
    def walk(request: Request, blocked: bool = False, neighbor: bool = False, retake: bool = False):
        check(request)
        rows = walkthrough(blocked=blocked, neighbor=neighbor)
        items = [{"role": role, "origin": "ORIGINAL"} for role in ("SEAL", "OPEN", "TARE")]
        if retake:
            items.append(
                {
                    "role": "SEALED_BOX",
                    "origin": "RETAKE",
                    "actor": "receiver",
                    "at": "2026-12-04T01:03:00Z",
                }
            )
        else:
            items.append({"role": "SEALED_BOX", "origin": "ORIGINAL"})
        return {
            "rows": rows,
            "missing": evaluate("RETURN", items)["missing"],
            "shortest": min(r["scan_interval_ms"] for r in rows),
            "longest": max(r["elapsed_ms"] for r in rows),
        }

    @app.get("/lab/offline")
    def offline(request: Request, station: str):
        check(request)
        from uuid import uuid4

        from core.uow import Context
        from lab.station import station_actor

        actor = station_actor(env, request, station) if station in ("ST-03", "RC-02") else None
        if not actor:
            raise HTTPException(404)
        return env.local.offline(Context("DEMO", actor, str(uuid4()), station), station)

    @app.post("/lab/anchor")
    def anchor(request: Request):
        check(request)
        rec = run_pending(env.dsns, "DEMO", env.vault, env.anchor_sign) or anchor_once(
            env.dsns["anchor"], "DEMO", env.vault, env.anchor_sign
        )
        return rec["body"] if rec else {"count": 0}

    root = Path(__file__).resolve().parents[1] / "public"
    if root.is_dir():
        app.mount("/", StaticFiles(directory=root, html=True))

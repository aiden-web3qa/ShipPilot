"""Only the WH1 station calls are exposed over TLS. No application or lab routes."""

import argparse
import asyncio
import json
import sqlite3
import ssl
import sys
import threading
from pathlib import Path

import uvicorn
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from core.common import Problem, decode, now, require
from pilot import net_hub as hub
from pilot import net_wire as wire
from pilot.persist_service import locked


class StationGateway:
    def __init__(self, home):
        self.home = home
        cfg = hub.profile(home)
        self.authority = f"{cfg['host']}:{cfg['port']}"

    async def dispatch(self, req):
        scope = req.scope
        route = req.url.path
        h = req.headers
        require(scope["scheme"] == "https" and h.getlist("host") == [self.authority], 403, "NET_HOST")
        require(
            not any(k in h for k in ("origin", "cookie", "transfer-encoding", "content-encoding"))
            and h.getlist("content-type") == ["application/json"],
            415,
            "NET_FORMAT",
        )
        auth = h.getlist("authorization")
        require(
            len(auth) == 1 and auth[0].startswith("Bearer ") and wire.hexkey(auth[0][7:]), 403, "NET_AUTH"
        )
        lengths = h.getlist("content-length")
        limit = wire.request_limit(route)
        require(
            len(lengths) == 1
            and lengths[0].isascii()
            and lengths[0].isdigit()
            and len(lengths[0]) <= len(str(limit))
            and 0 < int(lengths[0]) <= limit,
            413,
            "NET_SIZE",
        )
        buf = bytearray()
        async with asyncio.timeout(6):
            async for part in req.stream():
                buf.extend(part)
                require(len(buf) <= limit, 413, "NET_SIZE")
        require(len(buf) == int(lengths[0]), 422, "NET_SIZE")
        # Read the bounded POST body before closing an unknown route. Otherwise
        # TLS can close with unread input and the client receives only headers.
        require(
            req.method == "POST"
            and not scope.get("query_string")
            and route in wire.ROUTES
            and scope["raw_path"] == route.encode(),
            404,
            "NET_ROUTE",
        )
        return await run_in_threadpool(hub.remote, self.home, route, auth[0][7:], decode(bytes(buf)))

    async def __call__(self, scope, receive, send):
        try:
            result = await self.dispatch(Request(scope, receive))
            status = 200
        except Problem as exc:
            result, status = {"code": exc.code}, exc.status
        except Exception:
            result, status = {"code": "NET_UNAVAILABLE"}, 503
        await JSONResponse(result, status, headers={"Cache-Control": "no-store", "Connection": "close"})(
            scope, receive, send
        )


def check(home):
    cfg = hub.profile(home)
    cert = wire.private_path(home / "server.pem")
    key = wire.private_path(home / "server.key")
    require(cert.read_bytes() == cfg["certificate"].encode("ascii"), 409, "NET_CERT")
    x = hub.x509.load_pem_x509_certificate(cert.read_bytes())
    require(x.not_valid_before_utc <= now() < x.not_valid_after_utc, 409, "NET_CERT")
    ip = wire.address(cfg["host"], cfg["port"])
    require(
        x.extensions.get_extension_for_class(hub.x509.SubjectAlternativeName).value.get_values_for_type(
            hub.x509.IPAddress
        )
        == [ip],
        409,
        "NET_CERT",
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    with hub.transaction(home) as c:
        require(c.execute("pragma quick_check").fetchone()[0] == "ok", 409, "NET_DATABASE")
        require(not c.execute("pragma foreign_key_check").fetchone(), 409, "NET_DATABASE")
    return dict(
        host=cfg["host"],
        port=cfg["port"],
        fingerprint=cfg["fingerprint"],
        expires=x.not_valid_after_utc.isoformat(),
        simulated=True,
        production_open=False,
    )


def emit(data):
    print(json.dumps(data, ensure_ascii=False, allow_nan=False), flush=True)


def serve(home, console=False, *, lifecycle=None):
    wire.private_path(home / "identity.lock")
    with locked(wire.private_path(home)):
        info = check(home)
        if lifecycle is None:
            return _listen(home, console, info, None)
        failed = True
        try:
            lifecycle.starting(info)
            _listen(home, console, info, lifecycle)
            failed = False
        finally:
            lifecycle.finish(failed)


def _listen(home, console, info, lifecycle):
    config = uvicorn.Config(
        StationGateway(home),
        host=info["host"],
        port=info["port"],
        ssl_keyfile=str(home / "server.key"),
        ssl_certfile=str(home / "server.pem"),
        access_log=False,
        proxy_headers=False,
        log_level="critical",
        lifespan="off",
        timeout_keep_alive=3,
        limit_concurrency=40,
        timeout_graceful_shutdown=10,
        ws="none",
        server_header=False,
    )
    server = uvicorn.Server(config)
    stop = threading.Event()
    unhealthy = threading.Event()

    def monitor():
        while not server.started:
            if stop.wait(0.05):
                return
        if lifecycle is None:
            emit(dict(listening=True, **info))
        else:
            lifecycle.started(info)
        failures = 0
        while not stop.wait(0.5 if lifecycle else 1):
            if lifecycle and lifecycle.stop.is_set():
                server.should_exit = True
                return
            try:
                with hub.transaction(home) as c:
                    hub.store.tick(c, hub.seconds())
                failures = 0
            except Exception:
                failures += 1
                if failures >= 3:
                    unhealthy.set()
                    print("中央库监测异常，停止工位入口，请检查目录和磁盘。", file=sys.stderr, flush=True)
                    server.should_exit = True
                    return
            if lifecycle:
                lifecycle.pulse(failures)

    def supervise():
        try:
            monitor()
        except BaseException:
            unhealthy.set()
            server.should_exit = True

    def command():
        for line in sys.stdin:
            if line.strip() == "stop":
                break
        server.should_exit = True

    watch = threading.Thread(target=supervise, daemon=True)
    watch.start()
    if console:
        threading.Thread(target=command, daemon=True).start()
    try:
        server.run()
        require(server.started, 503, "NET_START")
        require(not unhealthy.is_set(), 503, "NET_DATABASE")
    finally:
        stop.set()
        watch.join(6)
        require(not watch.is_alive(), 503, "NET_STOP")


def main():
    parser = argparse.ArgumentParser(description="WH1 中央调度服务 · 仅测试包裹，未开放生产")
    commands = parser.add_subparsers(dest="op", required=True)
    for op in ("init", "check", "serve", "issue", "revoke", "state", "verify"):
        sub = commands.add_parser(op)
        sub.add_argument("--home", type=Path, required=True)
        if op == "init":
            sub.add_argument("--host", default="127.0.0.1")
            sub.add_argument("--port", type=int, default=hub.PORT)
        if op == "serve":
            sub.add_argument("--console", action="store_true", help="从标准输入读取 stop，输入关闭时停服")
        if op in ("issue", "revoke"):
            sub.add_argument("--station", choices=wire.STATIONS, required=True)
        if op == "verify":
            sub.add_argument("--receipt", required=True)
            sub.add_argument("--out", type=Path)
        if op == "issue":
            sub.add_argument("--out", type=Path, required=True)
        if op == "revoke":
            sub.add_argument("--device", required=True, help="当前设备标识或 PENDING")
    args = parser.parse_args()
    home = args.home
    try:
        if args.op == "init":
            hub.initialize(home, args.host, args.port)
            emit(check(home))
        elif args.op == "serve":
            from pilot.dr_runtime import configured, foreground

            if configured(home):
                foreground(home, args.console)
            else:
                serve(home, args.console)
        elif args.op == "check":
            emit(check(home))
        elif args.op == "verify":
            with hub.transaction(home) as c:
                result = hub.verify(c, args.receipt)
                if args.out:
                    require(not args.out.is_relative_to(home), 422, "NET_DIRECTORY")
                    hub.media.export(c, result, args.out)
            emit(result)
        elif args.op == "state":
            emit(hub.board(home))
        elif args.op == "issue":
            info = check(home)
            expires = hub.issue(home, args.station, args.out)
            emit(dict(station=args.station, expires=expires, fingerprint=info["fingerprint"]))
        else:
            hub.revoke(home, args.station, args.device)
            emit(dict(revoked=args.station))
        return 0
    except KeyboardInterrupt:
        return 0
    except (Problem, ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        print("操作失败", exc.code if isinstance(exc, Problem) else "NET_SETUP", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

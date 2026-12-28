"""Single-site HTTPS boundary. The desktop gateway is still loopback-only."""

import ipaddress
import os
import re
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

from starlette.requests import Request
from starlette.responses import JSONResponse

from core.common import Problem, decode, now, require, utc
from pilot import advice_model as model
from pilot.hosting_cost import Ledger

RELEASE = "1.7.0"
LISTEN = 17651
DOMAIN = re.compile(r"(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}")
LOCKED = ("/fault/", "/switch/", "/storage/", "/continuity/", "/network/", "/fleet/", "/trial/", "/bucket/")
POLICY = (
    b"default-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; "
    b"script-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'; "
    b"img-src 'self' blob: data:; media-src 'self' blob:; connect-src 'self' blob:; worker-src 'self' blob:"
)


def domain(name):
    if not isinstance(name, str) or not DOMAIN.fullmatch(name) or name.endswith("-"):
        raise ValueError("SITE_DOMAIN")
    return name


def secret_mode(path, info, uid):
    # systemd can project user ACL read access as a group read mask (0440).
    # Only trust that mask for its two root-managed, unit-local credentials.
    runtime = path.parent == Path("/run/credentials/shippilot.service") and path.name in {"guard", "astra"}
    runtime = runtime or path == Path("/run/credentials/shippilot-quality.service/astra")
    permitted = {0o400, 0o440} if runtime else {0o400, 0o600}
    return info.st_uid in (0, uid) and info.st_mode & 0o7777 in permitted


def read_secret(path):
    if (
        path.is_symlink()
        or not path.is_file()
        or path.stat().st_size > 8192
        or (os.name != "nt" and not secret_mode(path, path.stat(), os.getuid()))
    ):
        raise ValueError("CREDENTIAL_ACCESS")
    return path.read_text("utf8").strip()


def credentials(folder):
    # One root-provisioned destination. No browser request, environment URL, or provider fallback.
    key = read_secret(folder / "astra")
    if key == "disabled":
        return None
    if not re.fullmatch(r"[!-~]{8,512}", key):
        raise ValueError("ASTRA_BINDING")
    return "https://gugaapi.online/v1/chat/completions", key


class Site:
    def __init__(self, settings, guard):
        if type(settings) is not dict or set(settings) != {"domain", "allow", "daily", "tariff"}:
            raise ValueError("SITE_FIELDS")
        self.host = domain(settings["domain"])
        nets = settings["allow"]
        if not isinstance(nets, list) or len(nets) > 128 or not all(isinstance(n, str) for n in nets):
            raise ValueError("SITE_NETWORK")
        self.networks = [ipaddress.ip_network(n) for n in nets]
        self.daily = settings["daily"]
        if type(self.daily) is not int or not 1 <= self.daily <= 200:
            raise ValueError("SITE_LIMIT")
        if not re.fullmatch("[0-9a-f]{64}", guard):
            raise ValueError("SITE_GUARD")
        self.guard = guard.encode()
        self.tariff = settings["tariff"]
        self.started = now()
        self.requests = 0
        self.denied = 0
        self.errors = 0

    def accepts(self, req):
        h = req.headers
        if not req.client or req.client.host != "127.0.0.1":
            return False
        if any(len(h.getlist(k)) != 1 for k in ("host", "x-ship-guard", "x-ship-ip", "x-forwarded-proto")):
            return False
        if h["host"] != self.host or h["x-forwarded-proto"] != "https":
            return False
        if not secrets.compare_digest(h["x-ship-guard"].encode(), self.guard):
            return False
        try:
            peer = ipaddress.ip_address(h["x-ship-ip"])
        except ValueError:
            return False
        if req.scope["path"] == "/readyz":
            if str(peer) != "127.0.0.1" or req.method != "GET":
                return False
        elif self.networks and not any(peer in net for net in self.networks):
            return False
        if any(
            k in h
            for k in (
                "x-internal-key",
                "x-lab-key",
                "x-lab-proof",
                "x-contract-version",
                "authorization",
                "content-encoding",
                "upgrade",
            )
        ):
            return False
        if any(len(h.getlist(k)) > 1 for k in ("cookie", "content-length", "origin", "sec-fetch-site")):
            return False
        if h.get("sec-fetch-site") not in (None, "none", "same-origin"):
            return False
        origin = h.get("origin")
        if (req.method == "POST" or origin is not None) and origin != "https://" + self.host:
            return False
        path = req.scope["path"]
        if req.method not in ("GET", "POST") or not path.startswith("/") or path.startswith(LOCKED):
            return False
        if (
            "\\" in path
            or "//" in path
            or any(seg in (".", "..") for seg in path.split("/"))
            or not path.isprintable()
        ):
            return False
        if path.startswith("/identity/") and path.split("/")[-1] in ("setup", ""):
            return False
        if (
            path.startswith("/lab/")
            and path not in ("/lab/state", "/lab/device", "/lab/archive", "/lab/offline", "/lab/desk")
            and not path.startswith("/lab/archive/")
        ):
            return False
        return True


class Boundary:
    def __init__(self, app, site):
        self.site = site
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            return await send(dict(type="websocket.close", code=1008))
        req = Request(scope)
        site = self.site
        site.requests += 1
        if not site.accepts(req):
            site.denied += 1
            return await JSONResponse({"code": "SITE_DENIED"}, 403, headers={"Cache-Control": "no-store"})(
                scope, receive, send
            )
        local = b"127.0.0.1:" + str(LISTEN).encode()
        headers = [
            (k, v)
            for k, v in scope["headers"]
            if k.lower() not in {b"host", b"origin", b"forwarded", b"x-real-ip"}
            and not k.lower().startswith((b"x-forwarded-", b"x-ship-"))
        ]
        headers.append((b"host", local))
        if req.headers.get("origin"):
            headers.append((b"origin", b"http://" + local))

        async def secure(message):
            if message["type"] == "http.response.start":
                items = []
                for k, v in message["headers"]:
                    if k.lower() == b"set-cookie":
                        v += b"; Secure"
                    if k.lower() not in (
                        b"content-security-policy",
                        b"referrer-policy",
                        b"strict-transport-security",
                    ):
                        items.append((k, v))
                items.extend(
                    [
                        (b"content-security-policy", POLICY),
                        (b"referrer-policy", b"no-referrer"),
                        (b"strict-transport-security", b"max-age=15552000"),
                        (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
                    ]
                )
                message = dict(message, headers=items)
                if message["status"] >= 500:
                    site.errors += 1
                elif message["status"] in (401, 403, 429):
                    site.denied += 1
            await send(message)

        inner = dict(scope, headers=headers, scheme="http", server=("127.0.0.1", LISTEN))
        await self.app(inner, receive, secure)


def report(repo, site):
    import psycopg

    from pilot import advice_store
    from pilot.recognition import latest

    status = repo.state()
    try:
        with psycopg.connect(repo.env.owner, connect_timeout=3) as db:
            used = advice_store.used(db)
        spend = repo.meter.summary()
        quality = latest(repo.meter)
    except (sqlite3.Error, psycopg.Error, OSError) as exc:
        raise Problem(503, "SERVICE_CHECK") from exc
    cfg = model.settings()
    return dict(
        release=RELEASE,
        hardware=False,
        domain=site.host,
        at=utc(now()),
        started=utc(site.started),
        requests=site.requests,
        denied=site.denied,
        errors=site.errors,
        restricted=bool(site.networks),
        backup=dict(
            ok=status["healthy"],
            last=status["last_auto"],
            copies=len(status["backups"]),
            free=status["free_bytes"],
            interval=status["interval_minutes"],
        ),
        ai=dict(**cfg, used=max(used, spend["today"]), **spend),
        quality=quality,
    )


def operations(repo, req, user, data):
    rights = set(user["permissions"])
    require(rights & {"ops", "manage"} and not req.query_params, 403, "ACCESS_DENIED")
    if req.method == "POST":
        require("ops" in rights and "OPS" in user["roles"], 403, "ACCESS_DENIED")
        require(data == {"action": "backup"}, 422, "FIELDS")
        last = getattr(repo, "last_remote", None)
        require(not last or now() - last >= timedelta(minutes=5), 429, "BACKUP_WAIT")
        repo.last_remote = now()
        require(not repo.pending(), 409, "PENDING_CHANGE")
        try:
            repo.backup("manual", user["username"])
        except Problem:
            raise
        except Exception as exc:
            raise Problem(409, "BACKUP_FAILED") from exc
    return report(repo, repo.site)


@contextmanager
def open_site(base, site, bootstrap=None):
    from phase3.runtime import running
    from pilot.persist_service import Repository, locked

    home = base / "business"
    with locked(home):
        repo = Repository(home, base / "snapshots", interval=10, keep=14)
        repo.site = site
        repo.meter = Ledger(base, site.tariff)
        with repo.live() as env:
            if bootstrap:
                if not env.accounts.requires_setup():
                    raise ValueError("ALREADY_SETUP")
                env.accounts.dispatch(
                    "setup",
                    dict(
                        username=bootstrap[0],
                        password=bootstrap[1],
                        code=env.accounts.bootstrap,
                        display="账号安全管理员",
                    ),
                )
                repo.change()
            if env.accounts.requires_setup():
                raise ValueError("SETUP_REQUIRED")
            with running(env):
                yield Boundary(env.app, site)


def main():
    import argparse
    import getpass
    import sys

    import uvicorn

    p = argparse.ArgumentParser()
    p.add_argument("action", choices=("serve", "init", "init-stdin", "check"))
    args = p.parse_args()
    os.umask(0o077)
    base = Path("/var/lib/shippilot")
    secrets_dir = Path(os.environ.get("CREDENTIALS_DIRECTORY", "/etc/shippilot"))
    setup = args.action in ("init", "init-stdin")
    site = Site(
        decode(Path("/etc/shippilot/site.json").read_bytes()),
        secrets.token_hex(32) if setup else read_secret(secrets_dir / "guard"),
    )
    if args.action in ("init", "init-stdin"):
        if args.action == "init-stdin":
            if sys.stdin.isatty():
                raise SystemExit("PIPE_REQUIRED")
            name, value = sys.stdin.read(512).splitlines()
        else:
            if not sys.stdin.isatty():
                raise SystemExit("INTERACTIVE_SETUP_REQUIRED")
            name = input("Administrator login: ").strip()
            value = getpass.getpass("Initial password: ")
            if value != getpass.getpass("Repeat password: "):
                raise SystemExit("PASSWORD_MISMATCH")
        with open_site(base, site, (name, value)):
            print("Administrator initialized.")
        return
    model._CREDENTIALS = credentials(secrets_dir)
    os.environ["SHIP_AI_CLOUD"] = "1" if model._CREDENTIALS else "0"
    os.environ["SHIP_AI_DAILY"] = str(site.daily)
    if args.action == "check":
        from pilot.hosting_cost import prices

        prices(site.tariff)
        print(
            "OK",
            RELEASE,
            site.host,
            model.MODEL,
            model.EFFORT,
            "enabled" if model._CREDENTIALS else "disabled",
        )
        return
    with open_site(base, site) as app:
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=LISTEN,
                proxy_headers=False,
                ws="none",
                server_header=False,
                access_log=False,
                limit_concurrency=64,
                timeout_keep_alive=10,
                timeout_graceful_shutdown=75,
                log_level="warning",
            )
        )
        server.run()
        if not server.started:
            raise SystemExit("BIND_FAILED")


if __name__ == "__main__":
    main()

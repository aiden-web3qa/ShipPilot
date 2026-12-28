"""Local product boundary. Legacy lab utilities stay behind a separate startup mode."""

import asyncio
import json
import secrets

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from core.common import Problem, require
from lab.replay import Tape
from pilot.accounts import Accounts
from pilot.identity_policy import STATIONS, members, policy, project, sync_owner


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), 422, "FIELDS")
    return result


async def parse(req):
    require(req.headers.get("content-type", "").split(";")[0].strip() == "application/json", 415, "FIELDS")
    limit = (
        65536
        if req.url.path.startswith(
            ("/identity/", "/hosting/", "/fleet/", "/network/", "/chain/", "/orders/", "/advice/")
        )
        else 12582912
    )
    raw = bytearray()
    async for part in req.stream():
        require(len(raw) + len(part) <= limit, 413, "FIELDS")
        raw.extend(part)
    try:
        data = json.loads(raw.decode("utf8"), object_pairs_hook=unique)
        require(isinstance(data, dict), 422, "FIELDS")
        json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf8")
    except (ValueError, RecursionError) as exc:
        raise Problem(422, "FIELDS") from exc
    return data, bytes(raw)


def snapshot(env, user):
    perms = set(user["permissions"])
    sites = {s: env.shift_body(s) for s, p in STATIONS.items() if p in perms}
    auth: dict[str, dict[str, str]] = {
        name: {} for name in ("inspector", "source", "reviewer", "lead", "both", "appeal", user["username"])
    }
    auth.update({s: {"X-Station": s} for s in sites})
    return dict(
        **(
            {"net_enabled": True}
            if "manage" in perms and getattr(getattr(env, "repo", None), "network_home", None)
            else {}
        ),
        **(
            {"chain": True, "chain_station": getattr(env.repo, "node_station", "")}
            if hasattr(env, "repo")
            else {}
        ),
        pilot=True,
        storage=hasattr(env, "repo"),
        continuity=hasattr(env, "repo"),
        switching=hasattr(env, "repo"),
        trial=hasattr(env, "repo"),
        faults=hasattr(env, "repo"),
        phase2=True,
        phase3=True,
        auth=auth,
        shift=sites,
        reviewers=members(env, {"risk", "service", "approve"}) if "approve" in perms else [],
        managers=members(env, {"manage"}) if "manage" in perms else [],
        sample=Tape().steps[0]["body"] if perms.intersection({"shipping", "service"}) else None,
    )


def reply(data, status=200):
    return JSONResponse(
        data,
        status,
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
        },
    )


class Gateway:
    def __init__(self, app, env):
        self.app = app
        self.env = env
        self.accounts = env.accounts
        self.cookie = "ship_" + env.boot.replace("-", "")
        self.lock = asyncio.Lock()
        self.dirty = False

    def authenticate(self, req, token, touch=False):
        user = self.accounts.principal(token, touch=touch)
        expected = req.headers.get("x-user")
        require(expected is None or expected == user["username"], 401, "LOGIN_REQUIRED")
        if "sec-fetch-site" in req.headers:
            require(expected == user["username"], 401, "LOGIN_REQUIRED")
        return user

    def handle(self, req, data):
        path = req.url.path
        token = req.cookies.get(self.cookie, "")
        if path == "/identity/status" and req.method == "GET":
            try:
                user = self.accounts.principal(token, touch=False)
            except Problem:
                user = None
            return reply(dict(secure=True, setup=self.accounts.requires_setup(), user=user))
        if path.startswith("/identity/"):
            require(req.method == "POST", 405, "METHOD")
            op = path[len("/identity/") :]
            if op not in ("login", "setup"):
                self.authenticate(req, token)
            result, new = self.accounts.dispatch(op, data, token)
            if op in (
                "create",
                "update",
                "reset",
                "role_save",
                "role_delete",
                "password",
                "unlock",
                "setup",
            ):
                self.dirty = True
            response = reply(result)
            if new:
                response.set_cookie(self.cookie, new, httponly=True, samesite="strict")
            elif op == "logout":
                response.delete_cookie(self.cookie, httponly=True, samesite="strict")
            return response
        user = self.authenticate(req, token, req.method == "POST" or req.headers.get("x-active") == "1")
        require(not user["must_change"], 403, "PASSWORD_CHANGE_REQUIRED")
        req.state.principal = user
        if self.dirty:
            project(self.env)
            self.dirty = False
        repo = getattr(self.env,"repo",None)
        hosted=getattr(repo,"site",None)
        if path == "/lab/state" and req.method == "GET":
            state=snapshot(self.env,user)
            if hosted:
                state.update(hosted=True,continuity=False,switching=False,trial=False,faults=False)
            return reply(state)
        if hosted and path=="/hosting/state":
            from pilot.hosted import operations
            return reply(operations(repo,req,user,data))
        if repo and path.startswith("/samples/"):
            from pilot.sample_api import handle as samples
            return samples(repo, req, user, data)
        if repo and path.startswith("/advice/"):
            from pilot.advice_api import handle as advice

            return advice(repo, req, user, data)
        if repo and path.startswith("/dossier/"):
            from pilot.dossier_api import handle as dossier

            return dossier(repo, req, user, data)
        if repo and path.startswith("/orders/"):
            from pilot.trade_api import handle as orders

            return reply(orders(repo, req, user, data))
        if repo and path.startswith("/chain/"):
            from pilot.chain_api import handle

            return handle(repo, req, user, data)
        if repo and path.startswith("/network/"):
            from pilot.net_hub import handle as network

            return reply(network(repo, req, user, data))
        if repo and path.startswith("/fleet/"):
            from pilot.fleet import handle as fleet

            return reply(fleet(repo, req, user, data))
        if repo and path.startswith("/fault/"):
            from pilot.fault import handle as fault

            return reply(fault(repo, req, user, data))
        if repo and path.startswith("/trial/"):
            from pilot.trial import handle as trial

            return reply(trial(repo, req, user, data))
        if repo and path.startswith("/switch/"):
            from pilot.switchboard import handle as rollout

            return reply(rollout(repo, req, user, data))
        if repo and path.startswith("/continuity/"):
            from pilot.continuity import handle

            return reply(handle(repo, req, user, data))
        if repo and path.startswith("/storage/"):
            return reply(repo.http(req, user, data))
        station, local = policy(req, data, user["permissions"])
        if path == "/v3/timeproof":
            require(repo is not None, 403, "ACCESS_DENIED")
        if repo:
            from pilot.continuity import enforce
            from pilot.switch_policy import enforce as rollout_gate

            enforce(repo, station, path, req.method, action=data.get("action"))
            if repo.data.get("switching") and (req.method == "POST" or path == "/lab/archive"):
                from pilot.switchboard import monitor

                monitor(repo)
            rollout_gate(repo, station, path, req.method, data.get("action"))
            if req.method == "POST" and path == "/v3/timeproof":
                from pilot.fault import require_stamp

                require_stamp(repo)
            if req.method == "POST" and path == "/v1/shifts" and repo.data.get("trials"):
                from pilot.trial import admission

                admission(repo, station, user["username"])
        if repo and (req.method == "POST" or path.startswith(("/v1/downloads/", "/appeal/download/"))):
            repo.change()
        if path.startswith("/v1/returns/") and path.endswith(("/receipts", "/inspections")):
            from lab.floor import verify_operator

            verify_operator(self.env, user["username"], data)
        if "manage" in user["permissions"] and path in ("/shift/actions", "/workbench/management/state"):
            sync_owner(self.env)
        who = user["username"]
        signed = (
            self.env.local_headers(station, who=who) if local else self.env.headers(who, device=station)
        )
        if path.startswith("/lab/"):
            signed["X-Lab-Key"] = self.env.session
        req.scope["headers"] = [(k, v) for k, v in req.scope["headers"] if k.lower() != b"cookie"] + [
            (k.lower().encode(), v.encode()) for k, v in signed.items()
        ]
        return None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            await send(dict(type="websocket.close", code=1008))
            return
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        req = Request(scope, receive)
        path = scope["path"]
        h = req.headers
        try:
            server = scope.get("server")
            require(
                server
                and server[0] == "127.0.0.1"
                and h.getlist("host") == [f"127.0.0.1:{server[1]}"]
                and h.get("origin") in (None, "http://" + h["host"])
                and h.get("sec-fetch-site") in (None, "same-origin", "none"),
                403,
                "LOCAL_ONLY",
            )
            if (
                req.method == "GET"
                and (path in ("/", "/index.html", "/box.svg", "/readyz") or path.startswith("/assets/"))
            ) or (req.method == "PUT" and path.startswith("/bucket/")):
                return await self.app(scope, receive, send)
            if "x-internal-key" in h:
                require(
                    "origin" not in h
                    and req.client
                    and req.client.host == "127.0.0.1"
                    and path.startswith("/v1/")
                    and secrets.compare_digest(h["x-internal-key"].encode(), self.env.session.encode()),
                    403,
                    "ACCESS_DENIED",
                )
                return await self.app(scope, receive, send)
            require(
                not any(
                    k in h for k in ("authorization", "x-lab-key", "x-lab-proof", "x-contract-version")
                ),
                403,
                "ACCESS_DENIED",
            )
            require(len(req.query_params.multi_items()) == len(req.query_params), 422, "FIELDS")
            require(
                all(
                    len(h.getlist(k)) <= 1
                    for k in ("x-station", "x-user", "content-type", "x-workbench", "origin")
                ),
                422,
                "FIELDS",
            )
            data = {}
            forward = receive
            if req.method == "POST":
                require(h.get("x-workbench") == "1", 403, "LOCAL_ONLY")
                data, raw = await parse(req)
                pending = True

                async def replay():
                    nonlocal pending
                    if pending:
                        pending = False
                        return dict(type="http.request", body=raw, more_body=False)
                    return await receive()

                forward = replay
            async with self.lock:
                lock = getattr(self.env, "freeze", None)
                if lock:
                    await run_in_threadpool(lock.acquire)
                try:
                    response = await run_in_threadpool(self.handle, req, data)
                    if response is None:
                        await self.app(scope, forward, send)
                        return
                finally:
                    if lock:
                        lock.release()
        except Problem as exc:
            response = reply({"code": exc.code}, exc.status)
        await response(scope, receive, send)


def protect(env, path):
    env.accounts = Accounts(path)
    env.local.identities = True
    project(env)
    env.app.add_middleware(Gateway, env=env)
    return env.accounts

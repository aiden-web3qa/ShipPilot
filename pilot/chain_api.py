"""Authenticated station actions and access to manifest-listed originals."""

import io
import re
import sqlite3

from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from core.common import Problem, require
from pilot import chain_work
from pilot.chain_queue import ATTEMPT, PARCEL, Queue, enabled, valid
from pilot.identity import reply
from pilot.identity_policy import STATIONS

PREVIEWS = {
    "previews/top.mp4": "clips/top.ts",
    "previews/side.mp4": "clips/side.ts",
    "previews/intake-top.mp4": "intake/top.ts",
    "previews/intake-side.mp4": "intake/side.ts",
}
MEDIA = re.compile(
    r"(?:clips|intake|evidence)/[A-Za-z0-9_.-]+\.(?:png|jpg|jpeg|ts|json)|(?:attempt|scan|chain)\.json"
)


def central(queue, parcel):
    from pilot import unified_hub

    if parcel:
        items = unified_hub.list_records(queue.home, parcel=parcel)
    else:
        items = unified_hub.list_records(queue.home)
    with queue.lock:
        checks = dict(
            queue.db.execute("SELECT attempt, MAX(at) FROM history WHERE action='verify' GROUP BY attempt")
        )
    rows = []
    for item in items:
        w = item["weights"]
        if w and "product_g" in w:
            w = chain_work.weights(w)
        rows.append(
            dict(
                **item["chain"],
                **item["summary"],
                state="SYNCED",
                issue="",
                prompt="",
                prompt_id="",
                at=item["received_at"],
                weights=w or None,
                files=item["files"],
                verified_at=checks.get(item["attempt"], ""),
                digest=item["digest"],
            )
        )
    return rows


def snapshot(queue, station, parcel):
    manage = station == "central"
    return reply(
        dict(
            station=station,
            configured=not manage and chain_work.configured(queue.root, station),
            destination=queue.dest,
            inventory=queue.inventory.get(station),
            busy=queue.active is not None,
            rows=central(queue, parcel) if manage else queue.rows(station, parcel),
        )
    )


def serve(queue, station, attempt, name):
    from pilot import unified_hub

    original = PREVIEWS.get(name, name)
    try:
        if station == "central":
            raw = unified_hub.read(queue.home, attempt, original)
        else:
            with queue.lock:
                row = queue.get(station, attempt)
            raw = chain_work.local_bytes(queue.root, row, original)
        if name in PREVIEWS:
            from pilot.rc_review import _preview

            raw = _preview(io.BytesIO(raw))
    except Exception:
        return reply({"code": "CHAIN_MEDIA"}, 409)
    types = {
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "ts": "video/mp2t",
        "mp4": "video/mp4",
        "json": "application/json",
    }
    suffix = name.rsplit(".", 1)[1]
    disposition = "attachment" if suffix in ("json", "ts") else "inline"
    return Response(
        raw,
        media_type=types[suffix],
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'",
            "X-Frame-Options": "DENY",
            "Content-Disposition": f'{disposition}; filename="{attempt}-{name.replace("/", "-")}"',
        },
    )


class Media:
    """Release the global gateway freeze before reading or converting original video."""

    def __init__(self, *args):
        self.args = args

    async def __call__(self, scope, receive, send):
        response = await run_in_threadpool(serve, *self.args)
        await response(scope, receive, send)


def handle(repo, req, user, data):
    path = req.url.path
    require(
        (req.method, path) in (("GET", "/chain/state"), ("GET", "/chain/file"), ("POST", "/chain/actions")),
        404,
        "CHAIN_NOT_FOUND",
    )
    query = req.query_params
    station = data.get("station") if req.method == "POST" else query.get("station")
    require(type(station) is str and station in (*STATIONS, "central"), 422, "CHAIN_INPUT")
    require(
        STATIONS.get(station, "manage") in user["permissions"]
        and station == getattr(repo, "node_station", station),
        403,
        "CHAIN_DENIED",
    )
    try:
        if not getattr(repo, "chain", None):
            repo.chain = Queue(repo)
        q = repo.chain
        if path == "/chain/file":
            require(
                set(query) == {"station", "attempt", "name"}
                and valid(ATTEMPT, query["attempt"])
                and (query["name"] in PREVIEWS or valid(MEDIA, query["name"])),
                422,
                "CHAIN_INPUT",
            )
            require(
                enabled(repo, station)
                and "exports" not in repo.data.get("switching", {}).get("paused", ()),
                409,
                "CHAIN_DENIED",
            )
            return Media(q, station, query["attempt"], query["name"])
        if req.method == "POST":
            require(
                not query
                and len(req.headers.getlist("idempotency-key")) <= 1
                and req.headers.get("idempotency-key", data.get("command_id")) == data.get("command_id"),
                422,
                "CHAIN_INPUT",
            )
            q.command(user["username"], data)
        else:
            require(
                set(query) <= {"station", "parcel"}
                and ("parcel" not in query or valid(PARCEL, query["parcel"])),
                422,
                "CHAIN_INPUT",
            )
        return snapshot(q, station, query.get("parcel"))
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        raise Problem(409, "CHAIN_CONFIG") from exc

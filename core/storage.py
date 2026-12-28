"""Versioned private lab store. A PUT updates an attempt, never an already selected asset."""

import hashlib
import os
import secrets
import shutil
import threading
from datetime import timedelta
from uuid import uuid4

from fastapi import Request
from fastapi.responses import JSONResponse
from psycopg.types.json import Jsonb
from starlette.concurrency import run_in_threadpool

from core.common import Problem, now, require, utc
from core.evidence.register import can_see, record, uuid_text
from core.uow import Effect
from worker.claim import Queue

MIB = 1024**2


def plan(n, target=16 * MIB):
    require(0 < n <= 5 * 1024**4, 422, "OBJECT_TOO_LARGE")
    size = max(target, (n + 9999) // 10000)
    require(5 * MIB <= size <= 5 * 1024**3, 422, "PART_SIZE")
    count = (n + size - 1) // size
    require(1 <= count <= 10000, 422, "PART_COUNT")
    return ("SINGLE" if count == 1 else "MULTIPART", size, count)


def access(c, ctx, b):
    if "upload_id" in b:
        u = c.execute("select * from upload where upload_id=%s", (uuid_text(b["upload_id"]),)).fetchone()
        require(u, 404, "NOT_VISIBLE")
        eid = str(u["evidence_id"])
        aid = str(u["asset_id"])
    else:
        eid = b["evidence_id"]
        aid = uuid_text(b["asset_id"])
    r = record(c, eid, True)
    can_see(c, ctx, r, True)
    require(r["integrity"] != "QUARANTINED", 409, "QUARANTINED")
    if "manifest_sha256" in b:
        require(b["manifest_sha256"] == r["manifest_sha256"], 409, "MANIFEST_CONFLICT")
    a = c.execute(
        "select * from asset where evidence_id=%s and asset_id=%s for update", (eid, aid)
    ).fetchone()
    require(a, 404, "ASSET_UNKNOWN")
    if "upload_id" in b:
        u = c.execute("select * from upload where upload_id=%s for update", (b["upload_id"],)).fetchone()
    else:
        u = c.execute(
            "select * from upload where asset_id=%s and state in ('OPEN','MERGING','STORED') for update",
            (aid,),
        ).fetchone()
    return r, a, u


def parts(c, uid):
    return c.execute(
        "select number,etag,n_bytes as bytes,sha256 from upload_part where upload_id=%s order by number",
        (uid,),
    ).fetchall()


def view(c, u, cursor=None):
    uid = str(u["upload_id"])
    pos = 0
    if cursor:
        try:
            ident, offset = cursor.split(".")
            pos = int(offset)
            require(ident == uid and pos > 0, 422, "CURSOR")
        except ValueError as exc:
            raise Problem(422, "CURSOR") from exc
    data = parts(c, uid)
    require(pos == 0 or pos < len(data), 422, "CURSOR")
    end = pos + 2
    return dict(
        upload_id=uid,
        evidence_id=str(u["evidence_id"]),
        asset_id=str(u["asset_id"]),
        mode=u["mode"],
        status=u["state"],
        part_bytes=u["part_bytes"],
        parts=data[pos:end],
        next_cursor=uid + "." + str(end) if end < len(data) else None,
        version_id=u["version_id"],
    )


def read(c, ctx, uid, cursor):
    u = c.execute("select * from upload where upload_id=%s", (uuid_text(uid),)).fetchone()
    require(u, 404, "NOT_VISIBLE")
    can_see(c, ctx, record(c, str(u["evidence_id"])), True)
    return view(c, u, cursor)


def start(c, ctx, b, auth):
    r, a, u = auth
    if u and u["state"] == "OPEN" and u["expires_at"] <= now():
        c.execute("update upload set state='EXPIRED' where upload_id=%s", (u["upload_id"],))
        u = None
    if not u:
        require(
            not a["version_id"] and r["integrity"] in ("REGISTERED", "UPLOADING"), 409, "ALREADY_SELECTED"
        )
        mode, size, _ = plan(a["n_bytes"])
        uid = str(uuid4())
        u = c.execute(
            """insert into upload(tenant_id,upload_id,evidence_id,asset_id,stage_ref,mode,part_bytes,state,expires_at)
         values(%s,%s,%s,%s,%s,%s,%s,'OPEN',clock_timestamp()+interval '24 hours') returning *""",
            (ctx.tenant, uid, a["evidence_id"], a["asset_id"], uid, mode, size),
        ).fetchone()
        c.execute("update evidence set integrity='UPLOADING' where evidence_id=%s", (r["evidence_id"],))
    return Effect(view(c, u), "UPLOAD_STARTED", str(u["upload_id"]), r["version"])


class Store:
    def __init__(self, root):
        self.root = root
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.grants = {}
        self.lock = threading.Lock()
        self.origin = None
        self.lose_merge = False
        self.expire_once = False
        self.events = []
        self.abort_after_sign = False

    def path(self, stage, version):
        return self.root / uuid_text(stage) / "versions" / uuid_text(version)

    def grant(self, c, ctx, b, auth):
        r, a, u = auth
        require(u["state"] == "OPEN" and u["expires_at"] > now(), 409, "UPLOAD_NOT_OPEN")
        n = b["number"]
        length = min(u["part_bytes"], a["n_bytes"] - (n - 1) * u["part_bytes"])
        require(0 < length == b["bytes"], 422, "PART_RANGE")
        if not self.origin:
            raise Problem(503, "BUCKET_OFFLINE")
        expires = min(now() + timedelta(minutes=5), u["expires_at"])
        secret = secrets.token_urlsafe(32)
        headers = {"X-Content-SHA256": b["sha256"], "X-Part-Token": secret}
        with self.lock:
            self.grants = {k: v for k, v in self.grants.items() if v[2] > now()}
            self.grants[secret] = (ctx.tenant, dict(b), now() if self.expire_once else expires)
            self.expire_once = False
        return Effect(
            dict(
                number=n,
                method="PUT",
                url=self.origin + "/bucket/part",
                expires_at=utc(expires),
                headers=headers,
            ),
            "GRANT_PART",
            b["upload_id"],
            r["version"],
            detail={"number": n},
        )

    def permit(self, headers):
        grant = self.grants.get(headers.get("x-part-token", ""))
        if not grant or grant[2] <= now():
            raise Problem(403, "GRANT_EXPIRED")
        tenant, b, _ = grant
        require(
            headers.get("x-content-sha256") == b["sha256"]
            and headers.get("content-length") == str(b["bytes"]),
            422,
            "PART_HEADERS",
        )
        return tenant, b

    def store(self, db, headers, body):
        tenant, b = self.permit(headers)
        uid = b["upload_id"]
        require(
            len(body) == b["bytes"] and hashlib.sha256(body).hexdigest() == b["sha256"], 422, "BAD_PIECE"
        )
        with db.transaction(tenant) as c:
            u = c.execute("select * from upload where upload_id=%s for update", (uid,)).fetchone()
            require(u and u["state"] in ("OPEN", "STORED") and u["expires_at"] > now(), 409, "STAGE_CLOSED")
            ident = uuid4()
            part = self.root / u["stage_ref"] / "pieces" / str(ident)
            part.parent.mkdir(parents=True, exist_ok=True)
            with part.open("xb") as f:
                f.write(body)
                f.flush()
                os.fsync(f.fileno())
            etag = '"' + ident.hex + '"'
            if u["state"] == "OPEN":
                c.execute(
                    """insert into upload_part(tenant_id,upload_id,number,n_bytes,etag,sha256,piece_id)
                  values (%s,%s,%s,%s,%s,%s,%s) on conflict(tenant_id,upload_id,number) do update set n_bytes=excluded.n_bytes,etag=excluded.etag,sha256=excluded.sha256,piece_id=excluded.piece_id""",
                    (tenant, uid, b["number"], len(body), etag, b["sha256"], ident),
                )
            self.events.append(
                dict(
                    op="PUT" if u["state"] == "OPEN" else "ORPHAN",
                    upload=uid,
                    number=b["number"],
                    bytes=len(body),
                )
            )
        return etag

    def orphan_count(self, c):
        chosen = {str(v["piece_id"]) for v in c.execute("select piece_id from upload_part")}
        versions = {
            str(v["version_id"])
            for v in c.execute("select version_id from asset where version_id is not null")
        }
        return sum(f.name not in chosen for f in self.root.glob("*/pieces/*")) + sum(
            f.name not in versions for f in self.root.glob("*/versions/*")
        )

    def merge(self, c, ctx, b, auth):
        r, a, u = auth
        uid = b["upload_id"]
        stored = parts(c, uid)
        require(
            stored == b["parts"]
            and len(stored) == (a["n_bytes"] + u["part_bytes"] - 1) // u["part_bytes"]
            and all(
                p["number"] == i
                and p["bytes"] == min(u["part_bytes"], a["n_bytes"] - (i - 1) * u["part_bytes"])
                for i, p in enumerate(stored, 1)
            ),
            422,
            "PART_SET",
        )
        if u["state"] == "STORED":
            return Effect(view(c, u), "COMPLETE_REPLAY", uid, r["version"])
        require(
            u["state"] in ("OPEN", "MERGING") and not a["version_id"] and u["expires_at"] > now(),
            409,
            "ATTEMPT_EXPIRED",
        )
        stage = u["stage_ref"]
        directory = self.root / stage / "versions"
        directory.mkdir(parents=True, exist_ok=True)
        versions = list(directory.iterdir())
        if len(versions) > 1:
            c.execute(
                "update evidence set integrity='QUARANTINED', issue=%s where evidence_id=%s",
                (Jsonb(dict(reason="MULTIPLE_VERSIONS", asset=str(a["asset_id"]))), a["evidence_id"]),
            )
            u = c.execute(
                "update upload set state='FAILED' where upload_id=%s returning *", (uid,)
            ).fetchone()
            return Effect(view(c, u), "AMBIGUOUS_OBJECT", uid, r["version"], "OBJECT_QUARANTINED")
        if versions:
            version = uuid_text(versions[0].name)
        else:
            version = str(uuid4())
            tmp = directory.parent / (version + ".partial")
            with tmp.open("xb") as f:
                for piece in c.execute(
                    "select piece_id from upload_part where upload_id=%s order by number", (uid,)
                ):
                    with (directory.parent / "pieces" / str(piece["piece_id"])).open("rb") as src:
                        shutil.copyfileobj(src, f, 1024 * 1024)
                f.flush()
                os.fsync(f.fileno())
            tmp.rename(self.path(stage, version))
            self.events.append(dict(op="MERGE", upload=uid, version=version))
            if self.lose_merge:
                self.lose_merge = False
                raise Problem(503, "MERGE_RESPONSE_LOST")
        u = c.execute(
            "update upload set state='STORED',version_id=%s where upload_id=%s returning *", (version, uid)
        ).fetchone()
        require(
            c.execute(
                "update asset set object_ref=%s,version_id=%s where asset_id=%s and version_id is null",
                (stage, version, a["asset_id"]),
            ).rowcount,
            409,
            "VERSION_SELECTED",
        )
        eid = str(a["evidence_id"])
        if not c.execute(
            "select 1 from asset where evidence_id=%s and version_id is null", (eid,)
        ).fetchone():
            c.execute("update evidence set integrity='VERIFYING' where evidence_id=%s", (eid,))
            # access() locked this evidence row. Only its current server-side binding can
            # narrow verification to a single shop. Unbound uploads remain tenant-wide.
            ref = {"evidence_id": eid}
            if r["binding_status"] == "BOUND":
                active = c.execute(
                    """select b.order_id, o.shop_id from binding b
                    join sale_order o using (tenant_id,order_id)
                    where b.tenant_id=%s and b.evidence_id=%s and b.mapping_version=%s
                    and b.ended_at is null""",
                    (ctx.tenant, eid, r["mapping_version"]),
                ).fetchone()
                require(active, 409, "BINDING_CHANGED")
                ref.update(
                    shop=active["shop_id"],
                    order_id=active["order_id"],
                    mapping_version=r["mapping_version"],
                )
            Queue.enqueue(c, ctx.tenant, "VERIFY", eid, ref)
        return Effect(
            view(c, u), "OBJECT_STORED", uid, r["version"], "OBJECT_STORED", {"bytes": a["n_bytes"]}
        )

    def mount(self, app, db):
        @app.put("/bucket/part")
        async def put(request: Request):
            try:
                self.permit(request.headers)
                etag = await run_in_threadpool(self.store, db, request.headers, await request.body())
                return JSONResponse(dict(stored=True), headers={"ETag": etag})
            except Problem as e:
                return JSONResponse(dict(code=e.code), e.status)
            except OSError:
                return JSONResponse(dict(code="BUCKET_OFFLINE"), 503)

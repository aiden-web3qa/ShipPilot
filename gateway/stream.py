"""No reusable object URL. A new transaction rechecks every chunk."""

import re
from uuid import uuid4

from fastapi.responses import Response, StreamingResponse

from core import audit, cases, grants
from core.common import Problem, now, require
from core.evidence.register import can_see, record
from edge.seal import fingerprint


def bounds(header, size):
    if not header:
        return 0, size - 1
    r = re.fullmatch(r"bytes=(\d{0,18})-(\d{0,18})", header)
    if not r or not any(r.groups()):
        raise Problem(416, "RANGE")
    a, b = r.groups()
    lo = int(a) if a else max(size - int(b), 0)
    hi = min(int(b), size - 1) if a and b else size - 1
    require(0 <= lo <= hi < size, 416, "RANGE")
    return lo, hi


def authorize(c, x, gid):
    require(x.expires is None or x.expires > now().timestamp(), 401, "LOGIN_EXPIRED")
    a = c.execute(
        "select * from access_grant where grant_id=%s and actor_id=%s and revoked_at is null and expires_at>clock_timestamp()",
        (gid, x.actor),
    ).fetchone()
    require(a, 404, "NOT_VISIBLE")
    m = a["snapshot"]
    require("return_id" in m, 403, "LEGACY_GRANT")
    if a["asset_id"]:
        r = cases.case(c, m["return_id"], cases.shops(c, x), False)
        e = record(c, m["eid"])
        can_see(c, x, e)
        require(
            r["version"] == m["case_version"]
            and e["mapping_version"] == m["mapping"]
            and e["integrity"] == "VERIFIED"
            and any(str(k["evidence_id"]) == m["eid"] for k in cases.material(c, r)),
            409,
            "CHANGED",
        )
        obj = c.execute(
            "select * from asset where evidence_id=%s and asset_id=%s and version_id=%s and verified_at is not null",
            (m["eid"], a["asset_id"], a["resource_version"]),
        ).fetchone()
        require(obj, 409, "OBJECT_CHANGED")
    else:
        r = grants.authorized(c, x, m["return_id"])
        obj = grants.find(c, a["export_id"])
        grants.ready(c, r, obj, int(a["resource_version"]))
    require(grants.gate(c, r["shop_id"], "read")["revision"] == m["gate"], 409, "AUTH_CHANGED")
    return a, obj


def respond(db, deps, x, request, gid, preview):
    require(deps.exports and deps.storage, 503, "GATEWAY_OFFLINE")
    headers = {
        "Cache-Control": "private, no-store",
        "X-Request-ID": x.request_id,
        "X-Content-Type-Options": "nosniff",
    }
    with db.transaction(x.tenant) as c:
        if preview:
            j = grants.find(c, gid)
            r = grants.authorized(c, x, j["return_id"])
            grants.gate(c, r["shop_id"], "read")
            require(
                j["status"] in ("PREVIEW_ONLY", "READY")
                and j["expires_at"] > now()
                and grants.valid(c, r, j["snapshot"]),
                409,
                "STALE",
            )
            audit.append(c, x, "PREVIEW", gid, {})
            return Response(deps.exports.read(j, "pdf"), media_type="application/pdf", headers=headers)
        a, obj = authorize(c, x, gid)
        if a["asset_id"]:
            path = deps.storage.path(obj["object_ref"], obj["version_id"])
            require(
                path.is_file() and fingerprint(path) == (obj["n_bytes"], obj["sha256"]),
                503,
                "SOURCE_UNAVAILABLE",
            )
            size = obj["n_bytes"]
            data = None
        else:
            data = deps.exports.read(obj, "zip")
            size = len(data)
        ranges = request.headers.getlist("range")
        require(len(ranges) <= 1, 416, "RANGE")
        lo, hi = bounds(ranges[0] if ranges else None, size)
        lease = str(uuid4())
        c.execute(
            "insert into read_lease values(%s,%s,%s,clock_timestamp()+interval '60 seconds',null)",
            (x.tenant, lease, gid),
        )
        c.execute("insert into access_segment values(%s,%s,%s,%s,0,'ACTIVE')", (x.tenant, lease, lo, hi))
        audit.append(
            c, x, "READ_BEGIN", str(a["asset_id"] or a["export_id"]), dict(first=lo, last=hi, lease=lease)
        )

    def stream():
        p = lo
        try:
            while p <= hi:
                with db.transaction(x.tenant) as c:
                    authorize(c, x, gid)
                    require(
                        c.execute(
                            "update read_lease set expires_at=clock_timestamp()+interval '60 seconds' where lease_id=%s and closed_at is null and expires_at>now()",
                            (lease,),
                        ).rowcount,
                        409,
                        "LEASE",
                    )
                n = min(65536, hi - p + 1)
                if data is not None:
                    part = data[p : p + n]
                else:
                    with path.open("rb") as f:
                        f.seek(p)
                        part = f.read(n)
                require(len(part) == n, 503, "SHORT_READ")
                p += n
                yield part
        except (Problem, OSError):
            return
        finally:
            with db.transaction(x.tenant) as c:
                c.execute("update read_lease set closed_at=clock_timestamp() where lease_id=%s", (lease,))
                c.execute(
                    "update access_segment set bytes_sent=%s,outcome=%s where lease_id=%s",
                    (p - lo, "DONE" if p == hi + 1 else "STOPPED", lease),
                )
                audit.append(
                    c, x, "READ_END", lease, dict(sent=p - lo, outcome="DONE" if p == hi + 1 else "STOPPED")
                )

    headers.update(
        {
            "Accept-Ranges": "bytes",
            "Content-Length": str(hi - lo + 1),
            "Content-Disposition": "attachment; filename="
            + ("original.bin" if a["asset_id"] else "archive.zip"),
        }
    )
    if ranges:
        headers["Content-Range"] = f"bytes {lo}-{hi}/{size}"
    return StreamingResponse(
        stream(), status_code=206 if ranges else 200, media_type="application/octet-stream", headers=headers
    )

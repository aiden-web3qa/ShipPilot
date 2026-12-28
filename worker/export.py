import json
from pathlib import Path
from uuid import uuid4

from psycopg.types.json import Jsonb

from core import audit, cases, grants
from core.common import Problem, require
from core.evidence.register import uuid_text
from core.uow import Context
from templates.appeal import redact, render
from worker.bundle import pack, sha
from worker.claim import Queue


class Engine:
    def __init__(self, dsn, tenant, storage, keys, key, root):
        self.q = Queue(dsn, tenant)
        self.tenant = tenant
        self.storage, self.keys, self.key = storage, keys, key
        self.root = Path(root)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    def read(self, j, ext):
        require(ext in ("zip", "pdf", "png") and j["output_ref"], 409, "NO_FILE")
        file = self.root / uuid_text(j["output_ref"]) / ("archive." + ext)
        require(file.is_file() and not file.is_symlink(), 503, "OBJECT_UNAVAILABLE")
        data = file.read_bytes()
        if ext == "zip":
            require(sha(data) == j["zip_sha256"], 503, "CORRUPT_OUTPUT")
        else:
            require(
                sha(data) == file.parent.joinpath(ext + ".sha256").read_text("ascii"), 503, "CORRUPT_OUTPUT"
            )
        return data

    def build(self, s):
        issues = list(s["issues"])
        if issues and s["purpose"] == "SUBMISSION":
            return "BLOCKED", None, None, issues
        payload: dict[str, bytes] = {}
        origins = {}
        idx = []
        total = 0
        for m in s["sources"]:
            if not m["verified"]:
                continue
            for obj in m["objects"]:
                path = self.storage.path(obj["object_ref"], obj["version_id"])
                total += obj["bytes"]
                require(total <= 512 * 1024 * 1024 and path.is_file(), 409, "SOURCE_LIMIT")
                from edge.seal import fingerprint

                require(fingerprint(path) == (obj["bytes"], obj["sha256"]), 409, "SOURCE_CHANGED")
                origin = dict(
                    sha256=obj["sha256"],
                    role=obj["role"],
                    time=obj["time"],
                    version=obj["version_id"],
                    mapping=m["mapping"],
                )
                idx.append(origin)
                if obj["role"] in ("SEAL", "FRAME", "RETURN_OPEN") and len(payload) < 48:
                    require(obj["bytes"] <= 16 * 1024 * 1024, 422, "IMAGE_SIZE")
                    name = f"media/{len(payload) + 1:03d}.png"
                    raw = path.read_bytes()
                    require(sha(raw) == obj["sha256"], 409, "SOURCE_CHANGED")
                    payload[name] = redact(raw)
                    origins[name] = origin
        pdf, png = render(s, issues)
        token = str(uuid4())
        folder = self.root / token
        folder.mkdir(mode=0o700)
        for ext, data in [("pdf", pdf), ("png", png)]:
            (folder / ("archive." + ext)).write_bytes(data)
            (folder / (ext + ".sha256")).write_text(sha(data), encoding="ascii")
        if issues:
            return "PREVIEW_ONLY", token, None, issues
        payload["report.pdf"] = pdf
        payload["checks/summary.json"] = json.dumps(
            dict(snapshot=s["snapshot_id"], sources=idx, images="masked", rule=s["redaction"]),
            sort_keys=True,
        ).encode()
        origins["report.pdf"] = origins["checks/summary.json"] = dict(
            snapshot=s["snapshot_id"], input_digest=s["stamp"]
        )
        data = pack(s, payload, origins, self.key)
        (folder / "archive.zip").write_bytes(data)
        return "READY", token, sha(data), []

    def once(self):
        lease = self.q.claim("EXPORT", "export-" + str(uuid4()), 120)
        if not lease:
            return False
        ex = lease["input_ref"]["export_id"]
        who = Context(self.tenant, "export-worker", str(uuid4()))
        try:
            with self.q.tx() as c:
                grants.gate(c, lease["input_ref"]["shop"], "workers")
                j = c.execute(
                    """update export_job set status='BUILDING',version=version+1 where export_id=%s and status in ('QUEUED','BUILDING') returning *""",
                    (ex,),
                ).fetchone()
            if not j:
                return self.q.finish(lease)
            s = j["snapshot"]
            try:
                result = self.build(s)
            except (OSError, ValueError, Problem) as exc:
                result = ("FAILED", None, None, [exc.code if isinstance(exc, Problem) else "RENDER_FAILED"])

            def done(c):
                state, token, checksum, flags = result
                r = cases.case(c, j["return_id"])
                curr = grants.find(c, ex, True)
                if curr["status"] != "BUILDING" or curr["version"] != j["version"]:
                    return
                grants.gate(c, s["shop"], "workers")
                if state in ("PREVIEW_ONLY", "READY") and (
                    not grants.valid(c, r, s)
                    or not c.execute(
                        "select 1 from role_scope where actor_id=%s and shop_id=%s and role_code in ('APPEAL','SUPERVISOR') and revoked_at is null and expires_at>now()",
                        (s["actor"], s["shop"]),
                    ).fetchone()
                ):
                    state, token, checksum, flags = "REVOKED", None, None, ["STALE"]
                c.execute(
                    """update export_job set status=%s, version=version+1,output_ref=%s,zip_sha256=%s,blocking_reasons=%s,expires_at=clock_timestamp()+interval '1 day' where export_id=%s""",
                    (state, token, checksum, Jsonb(flags), ex),
                )
                audit.append(
                    c, who, "EXPORT_" + state, ex, dict(snapshot=s["snapshot_id"], sha256=checksum)
                )
                c.execute(
                    "insert into outbox(tenant_id,event_id,event_type,resource_id,version,scope,request_id) values(%s,%s,'EXPORT_RESULT',%s,%s,%s,%s)",
                    (
                        self.tenant,
                        uuid4(),
                        r["return_id"],
                        r["version"],
                        Jsonb(dict(shop_id=s["shop"])),
                        who.request_id,
                    ),
                )

            return self.q.finish(lease, done)
        except Exception:
            self.q.fail(lease, "EXPORT_INTERRUPTED")
            raise

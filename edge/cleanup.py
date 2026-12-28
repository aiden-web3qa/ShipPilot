"""Local station copies only. Every move is reversible until fresh confirmation."""

import json
from contextlib import contextmanager
from datetime import datetime
from uuid import uuid4

from core.common import Problem, now, require, utc, validate
from edge.runtime import transaction
from edge.seal import fingerprint, resolve
from edge.verify import verify


@contextmanager
def reader(db, eid, boot):
    token = str(uuid4())
    with transaction(db) as c:
        require(not active(c, eid), 409, "STAGED")
        c.execute("insert into local_reader values(?,?,?)", (eid, token, boot))
    try:
        yield token
    finally:
        with transaction(db) as c:
            c.execute("delete from local_reader where reader=?", (token,))


def active(c, eid):
    return c.execute(
        """select * from cleanup_intent join local_hold using(tenant,evidence_id,batch)
      where evidence_id=? and state in ('STAGED','CONFIRMED')""",
        (eid,),
    ).fetchone()


def paths(db, item, batch):
    src = resolve(db.parent, item["original"])
    require(
        src.stem == item["id"]
        and src.parent.name == item["id"]
        and str(src) == str(db.parent / item["original"]),
        409,
        "PATH_CHANGED",
    )
    dst = src.with_name(src.name + ".stage-" + batch)
    require(
        not dst.is_symlink() and dst.relative_to(db.parent).as_posix() == item["staged"], 409, "BAD_STAGE"
    )
    return src, dst


def valid(path, item):
    return path.is_file() and not path.is_symlink() and fingerprint(path) == (item["size"], item["sha256"])


def save(c, eid, batch, moves):
    c.execute(
        "update local_hold set move_list=?,updated_utc=? where evidence_id=? and batch=?",
        (json.dumps(moves), utc(now()), eid, batch),
    )


def stage(db, permit, keys, hook=None):
    validate("ReleasePermit", permit)
    eid = permit["evidence_id"]
    batch = permit["cleanup_batch"]
    require(
        permit["state"] == "ISSUED" and datetime.fromisoformat(permit["expires_at"]) > now(),
        409,
        "INVALID_PERMIT",
    )
    with transaction(db) as c:
        row = c.execute(
            """select * from sealed_manifest join transfer using(tenant,evidence_id) join trusted_receipt using(tenant,evidence_id) where evidence_id=?""",
            (eid,),
        ).fetchone()
        require(
            row
            and row["state"] == "VERIFIED"
            and not row["frozen"]
            and row["bound_version"] == permit["mapping_version"],
            409,
            "UNVERIFIED",
        )
        m = json.loads(row["body"])
        verify(json.loads(row["packet"]), m, row["tenant"], json.loads(row["objects"]), keys)
        require(
            m["station_id"] == permit["owner_station_id"]
            and m["evidence_id"] == eid
            and m["station_id"] in ("ST-03", "RC-02")
            and row["tenant"] == "DEMO",
            409,
            "STATION",
        )
        require(
            not active(c, eid)
            and not c.execute(
                "select 1 from cleanup_intent where evidence_id=? and batch=?", (eid, batch)
            ).fetchone()
            and not c.execute("select 1 from local_reader where evidence_id=?", (eid,)).fetchone(),
            409,
            "BUSY",
        )
        items = {a["asset_id"]: a for a in m["assets"]}
        moves = []
        for aid in permit["asset_ids"]:
            a = c.execute(
                "select * from local_asset where evidence_id=? and asset_id=? and state='HASHED'",
                (eid, aid),
            ).fetchone()
            require(a and aid in items, 409, "NOT_IN_MANIFEST")
            rel = a["rel_path"]
            item = dict(
                id=aid,
                original=rel,
                staged=rel + ".stage-" + batch,
                size=items[aid]["bytes"],
                sha256=items[aid]["sha256"],
                status="PENDING",
            )
            src, dst = paths(db, item, batch)
            require(valid(src, item) and not dst.exists(), 409, "FILE_CHANGED")
            moves.append(item)
        require(moves and len(set(permit["asset_ids"])) == len(moves), 409, "ASSET_SET")
        c.execute(
            "insert into cleanup_intent values(?,?,?,?,?,?,'STAGED')",
            (
                row["tenant"],
                eid,
                batch,
                permit["permit_id"],
                permit["expires_at"],
                permit["mapping_version"],
            ),
        )
        c.execute(
            "insert into local_hold values(?,?,?,?,?,?)",
            (row["tenant"], eid, batch, json.dumps(moves), json.dumps(permit), utc(now())),
        )
    try:
        for i, item in enumerate(moves):
            with transaction(db) as c:
                row = active(c, eid)
                require(row and row["state"] == "STAGED" and row["batch"] == batch, 409, "INTENT_CHANGED")
                src, dst = paths(db, item, batch)
                require(not dst.exists() and valid(src, item), 409, "FILE_CHANGED")
                src.rename(dst)
                if hook:
                    hook(i + 1)
                item["status"] = "MOVED"
                save(c, eid, batch, moves)
    except Exception:
        restore(db, eid)
        raise


def confirm_body(p, sha):
    return dict(
        permit_version=p["version"],
        cleanup_batch=p["cleanup_batch"],
        expected_evidence_version=p["evidence_version"],
        expected_mapping_version=p["mapping_version"],
        manifest_sha256=sha,
    )


def saved(c, eid, batch, item):
    c.execute(
        "insert or ignore into released_copy values('DEMO',?,?,?,?,?)",
        (eid, item["id"], batch, item["size"], utc(now())),
    )


def restore(db, eid):
    with transaction(db) as c:
        row = active(c, eid)
        if not row:
            return
        moves = json.loads(row["move_list"])
        batch = row["batch"]
        for item in moves:
            src, dst = paths(db, item, batch)
            if dst.exists():
                require(not src.exists() and valid(dst, item), 409, "RESTORE_CONFLICT")
                dst.rename(src)
            if (
                not src.exists()
                and item["status"] in ("REMOVING", "REMOVED")
                and row["state"] == "CONFIRMED"
            ):
                saved(c, eid, batch, item)
                item["status"] = "REMOVED"
            else:
                require(valid(src, item), 409, "COPY_MISSING")
                item["status"] = "RESTORED"
        save(c, eid, batch, moves)
        c.execute(
            "update cleanup_intent set state='CANCELLED' where evidence_id=? and batch=?", (eid, batch)
        )


def finish(db, eid, confirm, hook=None):
    try:
        with transaction(db) as c:
            row = active(c, eid)
            require(row, 409, "NO_INTENT")
            moves = json.loads(row["move_list"])
            p = json.loads(row["permit_body"])
            batch = row["batch"]
            sha = c.execute("select sha256 from sealed_manifest where evidence_id=?", (eid,)).fetchone()[0]
            require(
                [a["id"] for a in moves] == p["asset_ids"]
                and p["evidence_id"] == eid
                and batch == p["cleanup_batch"],
                409,
                "MOVES_CHANGED",
            )
            for item in moves:
                src, dst = paths(db, item, batch)
                require(
                    not src.exists()
                    and (
                        valid(dst, item)
                        or (
                            row["state"] == "CONFIRMED"
                            and item["status"] in ("REMOVED", "REMOVING")
                            and not dst.exists()
                        )
                    ),
                    409,
                    "INCOMPLETE_MOVE",
                )
        # A previously successful response is never persisted as an offline deletion ticket.
        result = confirm(confirm_body(p, sha))
        validate("ReleasePermit", result)
        require(result == dict(p, state="CONFIRMED", version=2), 409, "PERMIT_CHANGED")
        expiry = datetime.fromisoformat(result["expires_at"])
        with transaction(db) as c:
            require(
                now() < expiry
                and not c.execute("select 1 from local_reader where evidence_id=?", (eid,)).fetchone(),
                409,
                "EXPIRED_OR_BUSY",
            )
            require(
                c.execute(
                    "update cleanup_intent set state='CONFIRMED' where evidence_id=? and batch=? and state in ('STAGED','CONFIRMED')",
                    (eid, batch),
                ).rowcount,
                409,
                "NO_INTENT",
            )
        if hook:
            hook("confirmed")
        total = 0
        for item in moves:
            # A new dispute can revoke an already confirmed batch. Recheck
            # immediately before each irreversible local operation, outside SQLite.
            latest = confirm(confirm_body(p, sha))
            require(latest == result, 409, "PERMIT_CHANGED")
            src, dst = paths(db, item, batch)
            with transaction(db) as c:
                require(now() < expiry and active(c, eid)["batch"] == batch, 409, "EXPIRED")
                item["status"] = "REMOVING"
                save(c, eid, batch, moves)
            with transaction(db) as c:
                good = c.execute(
                    """select 1 from transfer where evidence_id=? and state='VERIFIED' and frozen=0 and bound_version=?""",
                    (eid, p["mapping_version"]),
                ).fetchone()
                require(good and active(c, eid)["batch"] == batch and not src.exists(), 409, "CHANGED")
                if dst.exists():
                    require(valid(dst, item) and now() < expiry, 409, "FILE_CHANGED")
                    dst.unlink()
                    total += item["size"]
                saved(c, eid, batch, item)
                item["status"] = "REMOVED"
                save(c, eid, batch, moves)
        with transaction(db) as c:
            c.execute(
                "update cleanup_intent set state='FINISHED' where evidence_id=? and batch=?", (eid, batch)
            )
        return total
    except Exception:
        restore(db, eid)
        raise


def restart(db, boot, confirm=None):
    with transaction(db) as c:
        c.execute("delete from local_reader where boot<>?", (boot,))
        rows = c.execute(
            "select evidence_id,state from cleanup_intent where state in ('STAGED','CONFIRMED')"
        ).fetchall()
    issues = []
    for eid, state in rows:
        why = "CLEANUP_RESTORED"
        try:
            if confirm:
                try:
                    finish(db, eid, lambda body, eid=eid: confirm(eid, body))
                    why = "CLEANUP_FINISHED"
                except Exception:
                    restore(db, eid)
            else:
                restore(db, eid)
        except (OSError, Problem, ValueError):
            with transaction(db) as c:
                c.execute("update transfer set frozen=1,state='QUARANTINED' where evidence_id=?", (eid,))
            why = "CLEANUP_ISOLATED"
        issues.append(dict(evidence_id=eid, station="*", reason=why, previous=state))
    return issues


class ReleaseClient:
    """Online adapter for selected station files. Retain a stable batch on request retries."""

    def __init__(self, db, http, headers, keys):
        self.db, self.http, self.headers, self.keys = db, http, headers, keys

    def _call(self, url, body=None, idem=None):
        r = (
            self.http.get(url, headers=self.headers())
            if body is None
            else self.http.post(url, headers=self.headers(idem or str(uuid4())), json=body)
        )
        if not r.is_success:
            try:
                code = r.json()["code"]
            except (ValueError, KeyError, TypeError):
                code = "RELEASE_UNAVAILABLE"
            raise Problem(r.status_code, code)
        return r.json()

    def confirm(self, eid, body):
        with transaction(self.db) as c:
            item = active(c, eid)
            require(item and item["batch"] == body["cleanup_batch"], 409, "NO_INTENT")
            p = json.loads(item["permit_body"])
            validate("ReleasePermit", p)
        return self._call("/v1/release-permits/" + p["permit_id"] + "/confirm", body)

    def recycle(self, eid, asset_ids, batch):
        with transaction(self.db) as c:
            row = c.execute(
                """select s.sha256,t.packet from sealed_manifest s join trusted_receipt t
              using(tenant,evidence_id) where s.evidence_id=?""",
                (eid,),
            ).fetchone()
            require(row and asset_ids, 409, "UNVERIFIED")
            packet = json.loads(row["packet"])
        url = "/v1/evidence/" + eid
        remote = self._call(url)
        require(
            remote["receipt"] == packet and remote["manifest_sha256"] == row["sha256"],
            409,
            "RECEIPT_CHANGED",
        )
        body = dict(
            receipt_id=packet["body"]["receipt_id"],
            manifest_sha256=row["sha256"],
            expected_evidence_version=remote["version"],
            expected_mapping_version=remote["mapping_version"],
            asset_ids=list(asset_ids),
            cleanup_batch=batch,
        )
        p = self._call(url + "/release-permits", body, batch)
        require(
            p["evidence_id"] == eid and p["asset_ids"] == body["asset_ids"] and p["cleanup_batch"] == batch,
            409,
            "PERMIT_CHANGED",
        )
        stage(self.db, p, self.keys)
        return finish(self.db, eid, lambda data: self.confirm(eid, data))

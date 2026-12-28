"""Resumable station transport. Every durable callback checks the current boot and lease epoch."""

import hashlib
import random
import time
from datetime import timedelta
from uuid import uuid4

import httpx

from core.common import Problem, now, require, utc
from edge.media.capture import tick
from edge.runtime import transaction
from edge.seal import fingerprint, resolve


class Lease:
    def __init__(self, path, eid, boot, seconds=120):
        self.path = path
        self.eid = eid
        self.boot = boot
        self.owner = str(uuid4())
        self.seconds = seconds
        with transaction(path) as c:
            self.station = c.execute(
                "select station from local_session where evidence_id=? and state='SEALED'", (eid,)
            ).fetchone()
            require(
                self.station
                and c.execute(
                    "select 1 from station_state where station=? and boot_id=?", (self.station[0], boot)
                ).fetchone(),
                409,
                "NEW_BOOT",
            )
            old = c.execute("select * from transfer_lease where evidence_id=?", (eid,)).fetchone()
            require(not old or old["boot_id"] != boot or old["tick_until"] <= tick(), 409, "LEASE_BUSY")
            row = c.execute(
                """update transfer set lease_epoch=lease_epoch+1,lease_owner=? where evidence_id=? and frozen=0 and state not in ('VERIFIED','QUARANTINED')
              and (retry_after_utc is null or retry_after_utc<=?) returning lease_epoch""",
                (self.owner, eid, utc(now())),
            ).fetchone()
            require(row, 409, "TRANSFER_BLOCKED")
            self.epoch = row[0]
            c.execute(
                "insert or replace into transfer_lease values('DEMO',?,?,?,?)",
                (eid, utc(now() + timedelta(seconds=seconds)), boot, tick() + seconds * 1000),
            )

    def active(self, c):
        return bool(
            c.execute(
                """select 1 from transfer join transfer_lease using(tenant,evidence_id)
            where evidence_id=? and lease_epoch=? and lease_owner=? and boot_id=? and tick_until>? and frozen=0""",
                (self.eid, self.epoch, self.owner, self.boot, tick()),
            ).fetchone()
        )

    def guard(self, c):
        require(self.active(c), 409, "OLD_LEASE")
        c.execute(
            "update transfer_lease set lease_until_utc=?,tick_until=? where evidence_id=?",
            (utc(now() + timedelta(seconds=self.seconds)), tick() + self.seconds * 1000, self.eid),
        )

    def release(self, delay=0):
        with transaction(self.path) as c:
            if not self.active(c):
                return False
            c.execute("delete from transfer_lease where evidence_id=?", (self.eid,))
            c.execute(
                "update transfer set lease_owner=null,retry_after_utc=? where evidence_id=?",
                (utc(now() + timedelta(seconds=delay)) if delay else None, self.eid),
            )
            return True

    def note(self, aid, why):
        with transaction(self.path) as c:
            self.guard(c)
            c.execute(
                "insert into retry_log values(?,?,?,?,?)", (self.eid, aid, self.epoch, why, utc(now()))
            )


def backoff(attempt):
    return min(300, 2 ** min(attempt, 9) + random.random())


class Client:
    def __init__(self, http, headers, lease, limit=32 * 1024 * 1024):
        self.http = http
        self.headers = headers
        self.lease = lease
        self.rate = limit
        self.interrupt_at = None
        self.drop_complete = False
        self.sent = []

    def call(self, url, obj=None, key=None):
        with transaction(self.lease.path) as c:
            self.lease.guard(c)
        response = (
            self.http.get(url, headers=self.headers())
            if obj is None
            else self.http.post(url, headers=self.headers(key or str(uuid4())), json=obj)
        )
        if not response.is_success:
            try:
                code = response.json().get("code", "UPSTREAM")
            except ValueError:
                code = "UPSTREAM"
            raise Problem(response.status_code, code)
        return response.json()

    def remote(self, uid):
        url = "/v1/uploads/" + uid
        result = self.call(url)
        table = list(result["parts"])
        nxt = result["next_cursor"]
        seen = set()
        while nxt:
            require(nxt not in seen, 409, "CURSOR_LOOP")
            seen.add(nxt)
            page = self.call(url + "?cursor=" + nxt)
            require(page["upload_id"] == uid, 409, "ATTEMPT_CHANGED")
            table.extend(page["parts"])
            nxt = page["next_cursor"]
        return result, {p["number"]: p for p in table}

    def send(self, asset, sha, rel):
        lease = self.lease
        path = resolve(lease.path.parent, rel)
        aid = asset["asset_id"]
        require(fingerprint(path) == (asset["bytes"], asset["sha256"]), 409, "SOURCE_CHANGED")
        u = self.call("/v1/uploads", dict(evidence_id=lease.eid, asset_id=aid, manifest_sha256=sha))
        uid = u["upload_id"]
        prefix = "/v1/uploads/" + uid
        with transaction(lease.path) as c:
            lease.guard(c)
            c.execute(
                "update upload_attempt set state='EXPIRED' where asset_id=? and upload_id!=? and state='OPEN'",
                (aid, uid),
            )
            c.execute(
                """insert into upload_attempt values('DEMO',?,?,?,?,?,?) on conflict(tenant,upload_id) do update set lease_epoch=excluded.lease_epoch,state=excluded.state""",
                (lease.eid, aid, uid, lease.epoch, "stage/" + uid, u["status"]),
            )
        u, remote = self.remote(uid)
        require(u["asset_id"] == aid and u["evidence_id"] == lease.eid, 409, "WRONG_OBJECT")
        ordered = []
        if u["status"] != "STORED":
            with path.open("rb") as f:
                n = 0
                while True:
                    offset = f.tell()
                    chunk = f.read(u["part_bytes"])
                    if not chunk:
                        break
                    n += 1
                    piece = dict(number=n, bytes=len(chunk), sha256=hashlib.sha256(chunk).hexdigest())
                    with transaction(lease.path) as c:
                        lease.guard(c)
                        saved = c.execute(
                            "select * from saved_part where upload_id=? and part_no=?", (uid, n)
                        ).fetchone()
                    there = remote.get(n)
                    if (
                        saved
                        and saved["offset_bytes"] == offset
                        and saved["n_bytes"] == len(chunk)
                        and saved["sha256"] == piece["sha256"]
                        and there == dict(piece, etag=saved["etag"])
                    ):
                        ordered.append(there)
                        continue
                    for _ in range(3):
                        grant = self.call(prefix + "/parts", piece)
                        require(grant["method"] == "PUT" and grant["number"] == n, 409, "PART_GRANT")
                        started = time.monotonic()
                        put = self.http.put(
                            grant["url"], headers=grant["headers"], content=chunk, follow_redirects=False
                        )
                        if put.status_code == 403:
                            lease.note(aid, "RENEW_GRANT")
                            continue
                        require(put.is_success and put.headers.get("ETag"), 503, "PART_REJECTED")
                        if self.rate:
                            time.sleep(max(0, len(chunk) / self.rate - (time.monotonic() - started)))
                        break
                    else:
                        raise Problem(503, "GRANT_EXPIRED")
                    row = dict(piece, etag=put.headers["ETag"])
                    with transaction(lease.path) as c:
                        lease.guard(c)
                        c.execute(
                            "insert or replace into saved_part values('DEMO',?,?,?,?,?,?)",
                            (uid, n, offset, len(chunk), row["etag"], row["sha256"]),
                        )
                    ordered.append(row)
                    self.sent.append((aid, n))
                    if self.interrupt_at == n:
                        self.interrupt_at = None
                        raise httpx.ConnectError("simulated disconnect")
            completion = dict(parts=ordered, manifest_sha256=sha)
            key = str(uuid4())
            try:
                u = self.call(prefix + "/complete", completion, key)
                if self.drop_complete:
                    self.drop_complete = False
                    raise httpx.ReadTimeout("simulated completion loss")
            except (httpx.TransportError, Problem) as exc:
                if isinstance(exc, Problem) and exc.status < 500:
                    raise
                lease.note(aid, "READ_AFTER_MERGE")
                u, _ = self.remote(uid)
                if u["status"] == "OPEN":
                    u = self.call(prefix + "/complete", completion, key)
                    if self.drop_complete:
                        self.drop_complete = False
                        lease.note(aid, "READ_AFTER_LOST_SUCCESS")
                        u, _ = self.remote(uid)
        require(u["status"] == "STORED" and u["version_id"], 409, "OBJECT_NOT_UNIQUE")
        with transaction(lease.path) as c:
            lease.guard(c)
            require(
                c.execute(
                    "update upload_attempt set state='STORED' where upload_id=? and lease_epoch=?",
                    (uid, lease.epoch),
                ).rowcount
                == 1,
                409,
                "OLD_LEASE",
            )
        return dict(
            asset_id=aid,
            bytes=asset["bytes"],
            sha256=asset["sha256"],
            object_ref=uid,
            version_id=u["version_id"],
        )

"""Record intent before creating files. Publish a manifest only after every digest is durable."""

import hashlib
import json
import os
from io import BytesIO
from uuid import uuid4

import av
import rfc8785

from core.common import now, require, utc
from edge.manifest import canonical, mapping
from edge.media.capture import Clip, tick
from edge.media.overlay import Overlay
from edge.media.probe import inspect_clip
from edge.media.timeline import at, clock, wall
from edge.runtime import bump, event, load, store, transaction
from edge.scale.service import payload


def durable(path):
    with path.open("r+b") as f:
        os.fsync(f.fileno())


def finish(path):
    durable(path)
    final = path.with_suffix("")
    if final.exists():
        raise FileExistsError(str(final))
    path.rename(final)
    durable(final)
    if os.name != "nt":
        fd = os.open(final.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return final


def fingerprint(path):
    with path.open("rb") as f:
        return os.fstat(f.fileno()).st_size, hashlib.file_digest(f, "sha256").hexdigest()


def resolve(root, rel):
    file = (root / rel).resolve()
    require(
        file.is_relative_to((root / "recordings").resolve()) and not (root / rel).is_symlink(),
        409,
        "BAD_ASSET_PATH",
    )
    return file


class Archive:
    def __init__(self, path, row, meta, hook=None):
        self.db = path
        self.row = row
        self.meta = meta
        self.sid = row["session_id"]
        self.ids = (row["tenant"], row["evidence_id"])
        self.base = path.parent / "recordings" / row["tenant"] / row["station"] / row["evidence_id"]
        self.hook = hook or (lambda phase: None)
        self.files = []
        self.frames = []
        self.gaps = []

    def expect(self, role, mime, ext, ms, view=None, source=None, origin=None):
        seq = len(self.files) + 1
        aid = str(uuid4())
        final = self.base / aid / (aid + ext)
        rel = final.relative_to(self.db.parent).as_posix()
        item = dict(
            asset_id=aid,
            seq=seq,
            role=role,
            media_type=mime,
            view=view,
            source_asset_id=source,
            captured_at=wall(self.meta, ms),
            clock=origin,
        )
        with transaction(self.db) as c:
            c.execute(
                "insert into local_asset values(?,?,?,?,?,null,null,'EXPECTED')", (*self.ids, aid, seq, rel)
            )
            c.execute("insert into capture_meta values(?,?,?,?)", (*self.ids, aid, json.dumps(item)))
            if origin:
                c.execute(
                    "insert into segment_clock values(?,?,?,?,?,?,?,?,?)",
                    (
                        *self.ids,
                        aid,
                        *[
                            origin[k]
                            for k in (
                                "camera_id",
                                "first_pts",
                                "time_base_num",
                                "time_base_den",
                                "first_mono_ms",
                                "uncertainty_ms",
                            )
                        ],
                    ),
                )
        final.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.files.append(item)
        return item, final.with_name(final.name + ".part")

    def publish(self, item, temp):
        self.hook("close")
        final = finish(temp)
        self.hook("rename")
        ids = (*self.ids, item["asset_id"])
        with transaction(self.db) as c:
            require(
                c.execute(
                    "update local_asset set state='CLOSED',file_size=? where tenant=? and evidence_id=? and asset_id=? and state='EXPECTED'",
                    (final.stat().st_size, *ids),
                ).rowcount,
                409,
                "DOUBLE_CLOSE",
            )
        n, h = fingerprint(final)
        self.hook("hash")
        with transaction(self.db) as c:
            require(
                c.execute(
                    "update local_asset set state='HASHED',sha256=? where tenant=? and evidence_id=? and asset_id=? and file_size=? and state='CLOSED'",
                    (h, *ids, n),
                ).rowcount,
                409,
                "HASH_RACE",
            )
        item.update(bytes=n, sha256=h)

    def write(self, buf, *args):
        item, p = self.expect(*args)
        with p.open("xb") as f:
            f.write(buf)
            f.flush()
            os.fsync(f.fileno())
        self.hook("write")
        self.publish(item, p)
        return item

    def commit(self, *, imported=None):
        with transaction(self.db) as c:
            row, d = load(c, self.sid)
            require(
                row["state"] == "CLOSING" and d.get("weight") and row["boot_id"] == self.row["boot_id"],
                409,
                "NOT_CLOSING",
            )
            weight = payload(c, row, d)
            events = [
                dict(seq=r["seq"], tick_ms=r["tick_ms"], kind=r["kind"], body=json.loads(r["body_json"]))
                for r in c.execute("select * from event_log where session_id=? order by seq", (self.sid,))
            ]
            samples = [
                dict(r)
                for r in c.execute(
                    "select * from raw_scale where session_id=? order by frame_no", (self.sid,)
                )
            ]
        seal = next(r["tick_ms"] for r in events if r["kind"] == "SEAL")
        lock = max(r["tick_ms"] for r in events if r["kind"] == "WEIGHT")
        stills = [("FRAME", lock), ("SEAL", seal)]
        if imported is not None:
            # Import commands occur after the recorded operation. Select stills on
            # the source timeline, never by the later HTTP command timestamps.
            require(
                d["scan"]["purpose"] == "SHIPMENT"
                and d.get("import_end_seq")
                and d["station_input"] == imported["source_sha256"],
                409,
                "IMPORT_SCOPE",
            )
            stills = [
                ("FRAME", d["t0"] + imported["parcel"]["scan_to_lock_ms"]),
                ("SEAL", max(f["ms"] for f in self.frames if f["view"] == "top")),
            ]
        if d["scan"]["purpose"] == "RETURN":
            initial = next((r["tick_ms"] for r in events if r["kind"] == "OUTSIDE"), d["t0"])
            stills.insert(0, ("FRAME", initial))
            if d.get("outside"):
                stills.extend([("FRAME", initial), ("SEAL", initial)])
            if d.get("opened"):
                opening = next(r["tick_ms"] for r in events if r["kind"] == "RETURN_OPEN")
                parts = d.get("checked_parts") or {}
                if parts.get("weight_version") != weight["weight_version"] or not parts.get("matched"):
                    self.gaps.append("UNPACK_WEIGHT_REVIEW")
                points = [f["ms"] for f in self.frames if f["view"] == "top" and opening <= f["ms"] <= seal]
                if points:
                    stills.append(("RETURN_OPEN", points[0]))
                else:
                    self.gaps.append("RETURN_OPEN_MISSING")
        refs = []
        for index, (role, target) in enumerate(stills):
            view = "side" if index == 3 and d.get("outside") else "top"
            choices = [r for r in self.frames if r["view"] == view]
            past = [r for r in choices if r["ms"] <= target]
            point = (past or choices[:1])[-1]
            aid = point["id"]
            with av.open(str(self.base / aid / (aid + ".ts"))) as raw:
                frame = next(f for f in raw.decode(video=0) if f.pts == point["pts"])
                buf = BytesIO()
                frame.to_image().save(buf, "PNG")
            snap = self.write(buf.getvalue(), role, "image/png", ".png", point["ms"], view, aid)
            refs.append(
                dict(
                    asset=snap["asset_id"],
                    event_ms=target,
                    actual_ms=point["ms"],
                    source=aid,
                    pts=point["pts"],
                )
            )
            if abs(target - point["ms"]) > 200:
                self.gaps.append(f"STILL:{target}-{point['ms']}")
        trace = dict(
            frames=self.frames, events=events, stills=refs, raw_scale=samples, weight=weight, gaps=self.gaps
        )
        if imported is not None:
            trace["imported"] = imported
        self.write(rfc8785.dumps(trace), "TRACE", "application/json", ".json", seal)
        manifest = dict(
            evidence_id=row["evidence_id"],
            purpose=d["scan"]["purpose"],
            station_id=row["station"],
            operator_id=d["actor"],
            manifest_version=1,
            scan_value=d["scan"]["scan_value"],
            recorded_at=d["recorded_at"],
            clock_status="UNKNOWN",
            assets=self.files,
            weight=weight,
            gaps=d["gaps"] + self.gaps,
            schema_version="1.1",
            local_ticket_id=d["scan"]["local_ticket_id"],
            session_id=self.sid,
            shift_ticket_id=row["ticket"],
            config_sha256=d["config"],
            boot_id=row["boot_id"],
            unreadable_reason=d["scan"]["unreadable_reason"],
        )
        body = canonical(manifest)
        sha = hashlib.sha256(body).hexdigest()
        self.hook("commit")
        with transaction(self.db) as c:
            current, data = load(c, self.sid)
            require(
                current["state"] == "CLOSING" and row["revision"] == current["revision"], 409, "STALE_SEAL"
            )
            actual = c.execute(
                "select asset_id,seq,file_size,sha256,state from local_asset where tenant=? and evidence_id=? order by seq",
                self.ids,
            ).fetchall()
            require(
                [tuple(a) for a in actual]
                == [(a["asset_id"], a["seq"], a["bytes"], a["sha256"], "HASHED") for a in self.files],
                409,
                "INCOMPLETE_SET",
            )
            c.execute(
                "insert into sealed_manifest values(?,?,?,?,?,?)",
                (*self.ids, sha, body, json.dumps(mapping(data)), utc(now())),
            )
            c.execute(
                "insert into transfer(tenant,evidence_id,manifest_sha256,state) values(?,?,?,'HASHED')",
                (*self.ids, sha),
            )
            elapsed = max(1, tick() - d["t0"])
            c.execute(
                "insert into capture_rate values(?,?)",
                (self.ids[1], sum(a["bytes"] for a in self.files) * 1000 // elapsed),
            )
            data.update(seal_ms=tick() - seal, manifest_sha256=sha, gaps=manifest["gaps"])
            event(c, current, "SEALED", dict(sha256=sha, assets=len(self.files), seal_ms=data["seal_ms"]))
            bump(c, current, "SEALED")
            store(c, current, data)
        return body


class Pair:
    def __init__(self, archive, view, start):
        self.a = archive
        self.view = view
        self.clock = clock(view, start)
        self.src, path = archive.expect("VIDEO", "video/mp2t", ".ts", start, view, None, self.clock)
        self.copy, out = archive.expect(
            "VIDEO", "video/mp2t", ".ts", start, view, self.src["asset_id"], self.clock
        )
        self.raw = Clip(path, view, live=True)
        self.stamped = Clip(out, view, live=True)
        self.overlay = Overlay(archive.sid, view)
        self.prev = 0
        self.last = start

    def append(self, label, timeline):
        n = self.raw.n
        from edge.media.capture import image

        capture = tick()
        if not n:
            self.clock["first_mono_ms"] = capture
            with transaction(self.a.db) as c:
                for entry in (self.src, self.copy):
                    entry["captured_at"] = wall(self.a.meta, capture)
                    c.execute(
                        "update segment_clock set first_mono_ms=? where asset_id=?",
                        (capture, entry["asset_id"]),
                    )
                    c.execute(
                        "update capture_meta set description=? where asset_id=?",
                        (json.dumps(entry), entry["asset_id"]),
                    )
        else:
            capture = max(capture, self.last + 1)
        delta = capture - self.clock["first_mono_ms"]
        pts = delta * 90
        self.end_pts = pts
        ms = at(self.clock, pts)
        self.last = ms
        state = timeline.value(self.a.sid, ms)
        size = self.raw.write(image(label, self.view, n, self.a.sid), delta)
        if size <= self.prev:
            raise OSError("OUTPUT_STALLED")
        self.prev = size
        self.stamped.write(self.overlay.render(self.raw.latest, n, wall(self.a.meta, ms), state), delta)
        self.a.frames.append(
            dict(
                id=self.src["asset_id"],
                copy=self.copy["asset_id"],
                view=self.view,
                pts=pts,
                ms=ms,
                status=state,
            )
        )
        self.a.hook("write")
        return size

    def close(self, label):
        self.release()
        for item, clip in [(self.src, self.raw), (self.copy, self.stamped)]:
            meta = inspect_clip(clip.path, label)
            require(
                meta["frames"] == self.raw.n
                and meta["first_pts"] == 0
                and meta["last_pts"] == self.end_pts,
                409,
                "FRAME_ORIGIN",
            )
            self.a.publish(item, clip.path)
        return dict(
            source=self.src["asset_id"],
            derivative=self.copy["asset_id"],
            frames=self.raw.n,
            bytes=self.src["bytes"],
        )

    def release(self):
        self.raw.close()
        self.stamped.close()

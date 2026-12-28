"""Return evidence writer for an isolated RC-02 business import.

The camera timeline and scale points belong to the observed test parcel. Opening,
custody and component checks are simulated business actions, never physical attestations.
"""

import hashlib
import json
from io import BytesIO
from pathlib import Path

import av
import rfc8785

from core.common import digest, now, utc
from edge.manifest import canonical, mapping
from edge.media.capture import tick
from edge.media.timeline import clock, wall
from edge.runtime import bump, event, load, store, transaction
from edge.scale.service import payload
from edge.seal import Archive
from pilot import rc_capture
from pilot.field_record import require
from pilot.live_lane_source import Source, _copy, imported, timeline
from pilot.rig_video import _marker

STATION = "RC-02"
TRACKING = "IN-9016"
RECEIVER = "fieldreturn"
TICKET = "RETURN-ONE"
CUSTODY = dict(slot="RC-SIM-01", hand_off_id="RC-HAND-01")
MAPPING = dict(
    order_id="O-2601", package_id="P-01", return_id="R-01", mapping_version=1, parent_evidence_id=None
)
STILLS = ("outside.png", "lock.png", "terminal.png", "side.png", "open-reference.png")
ROLES = ("FRAME", "FRAME", "SEAL", "FRAME", "RETURN_OPEN")


def context(report, source_hash, batch):
    return dict(
        imported(report, source_hash, batch),
        format="return-originals/1",
        station=STATION,
        tracking=TRACKING,
        purpose="RETURN",
        opening_basis="SIMULATED_FIRST_FRAME_AFTER_LOCK",
        inspection_simulated=True,
        custody_simulated=True,
    )


def frames(folder, report, assets, origin, lock, *, archived=False):
    """Read bounded streams and select by the media clock, not the later HTTP clock."""
    rows = report["camera"]["streams"]
    result = []
    snapshots = {}
    for row, asset in zip(rows, assets[:2], strict=True):
        view = row["role"]
        ident = asset["asset_id"]
        path = folder / ident / (ident + ".ts") if archived else folder / row["file"]
        items, _ = timeline(path, row, asset, False, lock)
        result.extend(items)
        if view == "top":
            before = [f for f in items if f["ms"] <= lock]
            after = [f for f in items if f["ms"] > lock]
            require(
                before and after and lock - before[-1]["ms"] <= 200 and after[0]["ms"] - lock <= 200,
                "OPEN_REFERENCE_MISSING",
            )
            chosen = {0: items[0], 1: before[-1], 2: items[-1], 4: after[0]}
        else:
            chosen = {3: items[0]}
        wanted = {f["pts"] for f in chosen.values()}
        selected = {}
        with av.open(path, format="mpegts") as media:
            media.streams.video[0].cctx.thread_count = 1
            for count, frame in enumerate(media.decode(video=0)):
                require(count < len(items) and frame.pts == items[count]["pts"], "FRAME_CHANGED")
                if report["camera_simulated"]:
                    mark, index, relative = _marker(frame.to_image())
                    require(
                        mark >> 4 == rc_capture._token(report["attempt"])
                        and mark & 15 == (9 if view == "top" else 10)
                        and index == count
                        and relative == count * 100 == items[count]["ms"] - origin - row["received_ms"],
                        "RC_MARKER",
                    )
                if frame.pts in wanted:
                    buffer = BytesIO()
                    frame.to_image().save(buffer, "PNG")
                    selected[frame.pts] = buffer.getvalue()
        require(selected.keys() == wanted, "FRAME_MISSING")
        for i, point in chosen.items():
            snapshots[i] = point, selected[point["pts"]]
    return result, [snapshots[i] for i in range(len(STILLS))]


def _publish(archive, row, data, weight, events, refs, source):
    """Publish all hashed parts or none; reject state or boot changes before commit."""
    trace = dict(
        frames=archive.frames,
        events=events,
        stills=refs,
        raw_scale=[],
        weight=weight,
        gaps=[],
        imported=source,
    )
    seal = next(e["tick_ms"] for e in events if e["kind"] == "SEAL")
    archive.write(rfc8785.dumps(trace), "TRACE", "application/json", ".json", seal)
    manifest = dict(
        evidence_id=row["evidence_id"],
        purpose="RETURN",
        station_id=STATION,
        operator_id=data["actor"],
        manifest_version=1,
        scan_value=TRACKING,
        recorded_at=data["recorded_at"],
        clock_status="UNKNOWN",
        assets=archive.files,
        weight=weight,
        gaps=[],
        schema_version="1.1",
        local_ticket_id=TICKET,
        session_id=archive.sid,
        shift_ticket_id=row["ticket"],
        config_sha256=data["config"],
        boot_id=row["boot_id"],
        unreadable_reason=None,
    )
    raw = canonical(manifest)
    sha = hashlib.sha256(raw).hexdigest()
    with transaction(archive.db) as db:
        current, meta = load(db, archive.sid)
        require(
            current["state"] == "CLOSING"
            and current["revision"] == row["revision"]
            and current["boot_id"] == row["boot_id"]
            and mapping(meta) == MAPPING
            and meta == data,
            "STALE_IMPORT",
        )
        inventory = db.execute(
            """select asset_id,seq,file_size,sha256,state from local_asset
               where tenant=? and evidence_id=? order by seq""",
            archive.ids,
        ).fetchall()
        require(
            [tuple(a) for a in inventory]
            == [(a["asset_id"], a["seq"], a["bytes"], a["sha256"], "HASHED") for a in archive.files],
            "INCOMPLETE_SET",
        )
        db.execute(
            "insert into sealed_manifest values(?,?,?,?,?,?)",
            (*archive.ids, sha, raw, json.dumps(MAPPING), utc(now())),
        )
        db.execute(
            "insert into transfer(tenant,evidence_id,manifest_sha256,state) values(?,?,?,'HASHED')",
            (*archive.ids, sha),
        )
        elapsed = max(1, tick() - meta["t0"])
        db.execute(
            "insert into capture_rate values(?,?)",
            (archive.ids[1], sum(a["bytes"] for a in archive.files) * 1000 // elapsed),
        )
        meta.update(seal_ms=tick() - seal, manifest_sha256=sha)
        event(db, current, "SEALED", dict(sha256=sha, assets=len(archive.files), seal_ms=meta["seal_ms"]))
        bump(db, current, "SEALED")
        store(db, current, meta)


def _close(archive, source, snaps, lock):
    with transaction(archive.db) as db:
        row, meta = load(db, archive.sid)
        require(
            row["state"] == "CLOSING"
            and row["boot_id"] == archive.row["boot_id"]
            and row["station"] == STATION
            and meta["actor"] == RECEIVER
            and mapping(meta) == MAPPING
            and meta["scan"]["scan_value"] == TRACKING
            and meta["scan"]["purpose"] == "RETURN"
            and meta["scan"]["local_ticket_id"] == TICKET
            and meta["trial_id"] == source["batch_id"]
            and meta.get("import_end_seq")
            and meta["station_input"] == source["source_sha256"]
            and meta["outside"]["slot"] == CUSTODY["slot"]
            and meta["outside"]["hand_off_id"] == CUSTODY["hand_off_id"]
            and meta["opened"]
            and meta["checked_parts"]["matched"]
            and meta["checked_parts"]["weight_version"] == meta["weight"]
            and not meta["issues"]
            and not meta["gaps"],
            "RETURN_SCOPE",
        )
        for view in meta["views"]:
            view["writing"] = False
        event(db, row, "ORIGINALS_CHECKED", dict(source_sha256=source["source_sha256"]))
        store(db, row, meta)
        weight = payload(db, row, meta)
        events = [
            dict(seq=r["seq"], tick_ms=r["tick_ms"], kind=r["kind"], body=json.loads(r["body_json"]))
            for r in db.execute("select * from event_log where session_id=? order by seq", (archive.sid,))
        ]
    refs = []
    for i, (point, raw) in enumerate(snaps):
        asset = archive.write(raw, ROLES[i], "image/png", ".png", point["ms"], point["view"], point["id"])
        refs.append(
            dict(
                asset=asset["asset_id"],
                event_ms=lock if i == 1 else point["ms"],
                actual_ms=point["ms"],
                source=point["id"],
                pts=point["pts"],
            )
        )
    _publish(archive, row, meta, weight, events, refs, source)


class ReturnSource(Source):
    def attach(self, env, batch):
        self.env = env
        self.context = context(self.report, self.source_hash, batch)
        env.supervisor.import_recorder = self.record

    def record(self, row, meta, stop):
        sid = row["session_id"]
        step = "IMPORT_SCOPE"
        try:
            require(
                row["station"] == STATION
                and meta["actor"] == RECEIVER
                and meta["scan"]["purpose"] == "RETURN"
                and meta["scan"]["scan_value"] == TRACKING
                and meta["trial_id"] == self.context["batch_id"]
                and meta["scan"]["local_ticket_id"] == TICKET
            )
            archive = Archive(self.env.edge, row, meta)
            origin = meta["t0"]
            streams = self.report["camera"]["streams"]
            first = origin + streams[0]["first_ms"]
            step = "IMPORT_FIRST_FRAME"
            require(not stop.wait(max(0, (first - tick()) / 1000)))
            require(
                self.env.supervisor.first(
                    sid, row["controller_epoch"], row["revision"], first, streams[0]["bytes"]
                )
            )
            lock = origin + self.context["parcel"]["scan_to_lock_ms"]
            step = "IMPORT_COPY"
            for stream in streams:
                role = stream["role"]
                start = origin + stream["received_ms"]
                asset, part = archive.expect(
                    "VIDEO", "video/mp2t", ".ts", start, role, None, clock(role, start, error=200)
                )
                _copy(self.folder / "clips" / stream["file"], part, stream)
                archive.publish(asset, part)
                require(asset["sha256"] == stream["sha256"])
            step = "IMPORT_TIMELINE"
            # Read the just-published bytes, not a second potentially changed copy
            # at the device location. The offline verifier replays the originals.
            archive.frames, snaps = frames(
                archive.base, self.report, archive.files, origin, lock, archived=True
            )
            step = "IMPORT_STOP"
            require(stop.wait(90))
            step = "IMPORT_SEAL"
            _close(archive, self.context, snaps, lock)
        except Exception as exc:
            self.error = (
                "OPEN_REFERENCE_MISSING"
                if isinstance(exc, ValueError) and str(exc) == "OPEN_REFERENCE_MISSING"
                else step
            )
            self.env.supervisor.fault(sid, self.error)


def verify_frames(folder: Path, report, docs, manifest, trace, origin, lock):
    assets = manifest["assets"]
    require(
        [a["role"] for a in assets] == ["VIDEO", "VIDEO", *ROLES, "TRACE"]
        and assets[-1]["sha256"] == digest(trace)
        and len(trace["stills"]) == len(STILLS),
        "RETURN_ASSETS",
    )
    meta = dict(recorded_at=manifest["recorded_at"], t0=origin)
    for stream, asset in zip(report["camera"]["streams"], assets[:2], strict=True):
        start = origin + stream["received_ms"]
        view = stream["role"]
        require(
            asset["view"] == view
            and asset["source_asset_id"] is None
            and asset["clock"] == clock(view, start, error=200)
            and asset["captured_at"] == wall(meta, start)
            and all(asset[k] == stream[k] for k in ("sha256", "bytes")),
            "ORIGINAL_MISMATCH",
        )
    combined, snaps = frames(folder / "clips", report, assets, origin, lock)
    require(trace["frames"] == combined, "RC_TIMELINE")
    for i, (point, raw) in enumerate(snaps):
        asset = assets[i + 2]
        require(
            trace["stills"][i]
            == dict(
                asset=asset["asset_id"],
                event_ms=lock if i == 1 else point["ms"],
                actual_ms=point["ms"],
                source=point["id"],
                pts=point["pts"],
            )
            and asset["source_asset_id"] == point["id"]
            and asset["view"] == point["view"]
            and asset["captured_at"] == wall(meta, point["ms"])
            and asset["bytes"] == len(raw)
            and asset["sha256"] == hashlib.sha256(raw).hexdigest()
            and raw == docs[STILLS[i]],
            "STILL_MISMATCH",
        )

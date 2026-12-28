"""An opt-in original stream recorder for one isolated, authenticated ST-03 import."""

import hashlib
import time
from datetime import datetime
from fractions import Fraction
from io import BytesIO

import av

from core.common import decode, digest
from edge.media.capture import tick
from edge.media.timeline import at, clock, wall
from edge.runtime import bump, event, load, store, transaction
from edge.scale.service import version
from edge.scale.window import CFG
from edge.seal import Archive
from edge.tare import FIELDS
from pilot.field_lane import TARE
from pilot.field_record import HEX, file_index, gate, read_file, require
from pilot.ports import LIGHTS, PACKAGES, VIEWS
from pilot.rig_video import _marker

SOURCE_FIELDS = (
    "attempt",
    "station",
    "started",
    "scan_at",
    "profile_sha256",
    "package",
    "light",
    "serial_simulated",
    "camera_simulated",
    "serial",
    "camera",
    "files",
)


def validate(folder, report):
    """Compare the independent input report to both fixed clip names before opening a DB."""
    require(not any(p.is_symlink() or p.is_junction() for p in (folder, *folder.absolute().parents)))
    require(
        report["station"] == "ST-03"
        and report["package"] in PACKAGES
        and report["light"] in LIGHTS
        and report["scanned"] is True
        and report["field_signed"] is report["production_open"] is False
        and report["simulated"] is True
        and type(report["serial_simulated"]) is bool
        and type(report["camera_simulated"]) is bool
        and len(report["attempt"]) == 32
        and HEX.fullmatch(report["attempt"] * 2)
        and HEX.fullmatch(report["profile_sha256"])
        and report["started"].endswith("Z")
        and report["scan_at"].endswith("Z")
        and datetime.fromisoformat(report["scan_at"]) >= datetime.fromisoformat(report["started"])
        and report["camera"]["scenario"] == report["fault"] == report["visual"] == "NORMAL"
        and not gate(report),
        "INPUT_SCOPE",
    )
    for key in ("serial", "camera"):
        require(report[key]["field_signed"] is report[key]["production_open"] is False, "INPUT_SCOPE")
    if report.get("format") == "station-attempt/1":
        require(
            decode(read_file(folder / "scan.json", 1024))
            == dict(attempt=report["attempt"], at=report["scan_at"]),
            "SCAN_MISMATCH",
        )
    streams = report["camera"]["streams"]
    require(
        file_index(folder) == report["files"] == {s["file"]: s["sha256"] for s in streams}, "CLIP_DIGEST"
    )
    lock = report["serial"]["parcel"]["scan_to_lock_ms"]
    for row in streams:
        require(
            (row["width"], row["height"]) in ((1920, 1080), (1280, 720))
            and row["fps"] in (10, 15, 25, 30)
            and type(row["seconds"]) is int
            and 2 <= row["seconds"] <= 30
            and row["received_ms"] <= lock <= row["last_received_ms"] <= 32000,
            "INPUT_WINDOW",
        )
    return digest({k: report[k] for k in SOURCE_FIELDS})


def imported(report, source_hash, batch):
    return dict(
        format="station-originals/1",
        attempt=report["attempt"],
        source_sha256=source_hash,
        batch_id=batch,
        scan_at=report["scan_at"],
        serial_simulated=report["serial_simulated"],
        camera_simulated=report["camera_simulated"],
        serial_protocol=report["serial"]["protocol"],
        parcel=report["serial"]["parcel"],
        clips=report["files"],
        tare=TARE,
        tare_basis="FIXED_TEST_PARCEL",
        timeline="AUTHENTICATED_IMPORT",
        seal_frame="LAST_TOP_FRAME",
    )


def points(scan_at, parcel, origin):
    """Represent each decoded load point, including the actual post-lock checks, exactly once."""
    start = parcel["scan_to_lock_ms"] - parcel["lock_ms"]
    utc_start = round(datetime.fromisoformat(scan_at).timestamp() * 1000) + start
    load_rows = [row for row in parcel["trace"] if row["phase"] == "LOAD"]
    rows = [
        dict(
            ts_ms=utc_start + s["mono_ms"],
            mono_ms=origin + start + s["mono_ms"],
            weight_g=s["mg"] / 1000,
            seq=i,
            stable=s["mono_ms"] == parcel["lock_ms"],
            device_seq=s["seq"],
            device_stable=s["stable"],
            window_epoch=1,
        )
        for i, s in enumerate(load_rows, 1)
    ]
    require(sum(p["stable"] for p in rows) == 1, "LOCK_POINT")
    return rows


def timeline(path, row, asset, simulated, lock, stills=None):
    """Replay transport-stream PTS. Reject excess frames before materializing them."""
    count = row["frames"]
    require(0 < count <= 900)
    frames: list[dict] = []
    token = None
    with av.open(path, format="mpegts") as media:
        require(len(media.streams) == 1 and media.streams.video[0].cctx.name == "h264")
        media.streams.video[0].cctx.thread_count = 1
        for i, f in enumerate(media.decode(video=0)):
            require(
                i < count
                and f.pts is not None
                and f.time_base == Fraction(1, 90000)
                and (f.width, f.height) == (row["width"], row["height"])
                and ((i == 0 and f.key_frame and f.pts == 0) or (i > 0 and f.pts > frames[-1]["pts"])),
                "CLIP_FRAME",
            )
            ms = at(asset["clock"], f.pts)
            if simulated:
                mark, seq, relative = _marker(f.to_image())
                if token is None:
                    token = mark >> 4
                require(
                    mark >> 4 == token
                    and mark & 15 == VIEWS.index(row["role"]) + 1
                    and seq == i
                    and relative == i * 100 == ms - asset["clock"]["first_mono_ms"],
                    "CLIP_MARKER",
                )
            if stills is not None and f.pts in stills:
                buf = BytesIO()
                f.to_image().save(buf, "PNG")
                stills[f.pts] = buf.getvalue()
            frames.append(dict(id=asset["asset_id"], view=row["role"], pts=f.pts, ms=ms))
    require(
        len(frames) == count
        and frames[0]["ms"] <= lock <= frames[-1]["ms"] + 200
        and abs(frames[-1]["ms"] - frames[0]["ms"] - (row["last_received_ms"] - row["received_ms"])) <= 200
        and max(b["ms"] - a["ms"] for a, b in zip(frames, frames[1:], strict=False)) == row["max_gap_ms"],
        "CLIP_TIMING",
    )
    return frames, token


def _copy(path, part, expected):
    require(path.is_file() and not path.is_symlink() and not path.is_junction(), "CLIP_PATH")
    remaining = expected["bytes"]
    hasher = hashlib.sha256()
    with path.open("rb") as src, part.open("xb") as dest:
        while remaining:
            data = src.read(min(1024 * 1024, remaining))
            require(data, "CLIP_SHORT")
            hasher.update(data)
            dest.write(data)
            remaining -= len(data)
        require(not src.read(1) and hasher.hexdigest() == expected["sha256"], "CLIP_DIGEST")


class Source:
    def __init__(self, folder, report, source_hash):
        self.folder = folder
        self.report = report
        self.source_hash = source_hash
        self.error: str | None = None

    def attach(self, env, batch):
        self.env = env
        self.context = imported(self.report, self.source_hash, batch)
        env.supervisor.import_recorder = self.record

    def record(self, row, meta, stop):
        """Only this temporary supervisor receives the fixed, prevalidated source."""
        sid = row["session_id"]
        try:
            require(
                row["station"] == "ST-03"
                and meta["actor"] == "fieldship"
                and meta["scan"]["scan_value"] == "OUT-0081"
                and meta["trial_id"] == self.context["batch_id"],
                "IMPORT_SCOPE",
            )
            archive = Archive(self.env.edge, row, meta)
            streams = self.report["camera"]["streams"]
            origin = meta["t0"]
            top = streams[0]
            first = origin + top["first_ms"]
            require(not stop.wait(max(0, (first - tick()) / 1000)), "IMPORT_STOP")
            require(
                self.env.supervisor.first(
                    sid, row["controller_epoch"], row["revision"], first, top["bytes"]
                ),
                "IMPORT_FIRST",
            )
            lock = origin + self.context["parcel"]["scan_to_lock_ms"]
            pair = set()
            for stream in streams:
                role = stream["role"]
                start = origin + stream["received_ms"]
                asset, part = archive.expect(
                    "VIDEO", "video/mp2t", ".ts", start, role, None, clock(role, start, error=200)
                )
                _copy(self.folder / "clips" / stream["file"], part, stream)
                frames, token = timeline(part, stream, asset, self.report["camera_simulated"], lock)
                pair.add(token)
                archive.frames.extend(frames)
                archive.publish(asset, part)
                require(asset["sha256"] == stream["sha256"], "CLIP_DIGEST")
            require(len(pair) == 1, "MIXED_ATTEMPTS")
            require(stop.wait(90), "IMPORT_TIMEOUT")
            with transaction(self.env.edge) as db:
                current, data = load(db, sid)
                require(
                    current["state"] == "CLOSING" and current["boot_id"] == row["boot_id"], "IMPORT_STATE"
                )
                for view in data["views"]:
                    view["writing"] = False
                event(db, current, "ORIGINALS_CHECKED", dict(source_sha256=self.source_hash))
                store(db, current, data)
            archive.commit(imported=self.context)
        except Exception:
            self.error = "ORIGINAL_IMPORT"
            self.env.supervisor.fault(sid, "ORIGINAL_IMPORT")

    def weigh(self, sid):
        """Import the decoded data. Never create simulated scale packets in this path."""
        with transaction(self.env.edge) as db:
            _, data = load(db, sid)
        origin = data["t0"]
        parcel = self.context["parcel"]
        rows = points(self.report["scan_at"], parcel, origin)
        # Use a monotonic replay clock for H08; keep source UTC and relative measurements in TRACE.
        end = max(
            [origin + s["last_received_ms"] for s in self.report["camera"]["streams"]]
            + [rows[-1]["mono_ms"]]
        )
        time.sleep(max(0, (end - tick()) / 1000))
        with transaction(self.env.edge) as db:
            active, d = load(db, sid)
            require(active["state"] == "RECORDING" and not d.get("weight"), "IMPORT_STATE")
            for p in rows:
                db.execute(
                    "insert into sample values(?,?,?,?,?,?,?,?,?,?)",
                    (
                        active["tenant"],
                        sid,
                        p["seq"],
                        1,
                        p["device_seq"],
                        p["mono_ms"],
                        p["ts_ms"],
                        round(p["weight_g"] * 1000),
                        p["device_stable"],
                        p["stable"],
                    ),
                )
            lock = next(p for p in rows if p["stable"])
            d.update(
                station_input=self.source_hash,
                gross=parcel["locked_g"] * 1000,
                gross_first=1,
                lock_seq=lock["seq"],
                import_end_seq=len(rows),
                start_seq=lock["seq"] - CFG["samples"] + 1,
                locked_at=wall(d, lock["mono_ms"]),
                sources={k: dict(mg=v * 1000, basis="FIXED_TEST_PARCEL") for k, v in TARE.items() if v},
            )
            event(db, active, "FIXED_TEST_TARE", TARE)
            version(db, active, d, {k: dict(mg=None, source="UNKNOWN") for k in FIELDS}, None)
            bump(db, active, "RECORDING")
            store(db, active, d)

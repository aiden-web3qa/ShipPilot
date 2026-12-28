"""Continuous paired recording through final inspection, then independent frame extraction."""

import hashlib
import io
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import av

from pilot import field_camera as video
from pilot import rc_capture
from pilot.field_record import require
from pilot.ports import VIEWS

MAX_SECONDS = 150
MAX_SIZE = 256 * 1024**2
FRAMES = ("outside", "opened", "packaging", "ice", "product", "inspection")
FAULTS = ("OCCLUDED", "FRAME_GAP", "FOREIGN_FRAME", "CLOCK_SKEW")


def _tag(attempt, role):
    return (rc_capture._token(attempt) << 4) | 4 | (VIEWS.index(role) + 1)


def _virtual(tag, count, fault):
    # The simulation uses a virtual timeline. No synthetic read latency is
    # ever reported as a measurement of actual cameras or storage.
    for seq in range(count):
        if seq == 6 and fault == "FRAME_GAP":
            continue
        image = video._frame(
            tag ^ 8 if seq == 6 and fault == "FOREIGN_FRAME" else tag,
            seq,
            350 if fault == "CLOCK_SKEW" else 0,
        )
        if seq == 6 and fault == "OCCLUDED":
            image.paste("black", (0, 0, *image.size))
        frame = av.VideoFrame.from_image(image)
        frame.time_base = video._MS
        frame.pts = seq * 100
        yield frame


def _stream(out, role, cfg, origin, source, simulated):
    path = out / (role + ".ts")
    row = dict(
        role=role,
        file=path.name,
        width=cfg["width"],
        height=cfg["height"],
        fps=cfg["fps"],
        first_ms=None,
        max_gap_ms=0,
        max_read_ms=0,
    )
    with closing(source):
        stamps = video._record(path, source, cfg, origin, row)
    require(len(stamps) >= 2 and row["first_ms"] is not None, "INTAKE_CLIP")
    if simulated:
        for key in ("first_ms", "last_received_ms", "actual_fps_x100", "max_read_ms", "flush_ms"):
            del row[key]
        row.update(received_ms=0)
    else:
        row.update(device_sha256=hashlib.sha256(cfg[role].lower().encode("ascii")).hexdigest())
    return row | dict(frames=len(stamps), duration_ms=stamps[-1])


def simulate(out, attempt, inspection_ms, fault):
    count = (inspection_ms + 500) // 100
    cfg = video.SIM | dict(seconds=(count + 9) // 10)

    def capture(role):
        stream = _virtual(_tag(attempt, role), count, fault if role == "top" else "NORMAL")
        return _stream(out, role, cfg, time.monotonic_ns(), stream, True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(capture, VIEWS))


class Pair:
    """Runs in the USB watchdog process. Stops on first fault or a fixed safety deadline."""

    def __init__(self, out, cameras, origin):
        self.out = Path(out)
        self.cfg = video.validate_config(cameras) | dict(seconds=MAX_SECONDS)
        self.origin = origin
        self.stop = threading.Event()
        self.ready = {role: threading.Event() for role in VIEWS}
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.jobs = [self.pool.submit(self.capture, role) for role in VIEWS]

    def capture(self, role):
        def feed():
            offset = None
            previous = None
            with closing(video._direct(self.cfg, role)) as frames:
                for frame in frames:
                    if self.stop.is_set():
                        return
                    at = video._elapsed(self.origin)
                    require(at < MAX_SECONDS * 1000, "INTAKE_TIMEOUT")
                    require(frame.pts is not None and frame.time_base, "INTAKE_FRAME")
                    ms = round(frame.pts * frame.time_base * 1000)
                    if offset is None:
                        offset = at - ms
                    # The first and last frames alone cannot reveal buffering
                    # midway through an opening. Bound every frame's offset.
                    require(abs(at - ms - offset) <= video.OFFSET_LIMIT, "INTAKE_TIMING")
                    if previous is not None:
                        require(0 < (ms - previous) * self.cfg["fps"] <= 1700, "INTAKE_TIMING")
                    previous = ms
                    yield frame
                    self.ready[role].set()

        return _stream(self.out, role, self.cfg, self.origin, feed(), False)

    def check(self):
        require(video._elapsed(self.origin) < MAX_SECONDS * 1000, "INTAKE_TIMEOUT")
        require(not any(job.done() for job in self.jobs), "INTAKE_CAMERA")

    def wait(self):
        for event in self.ready.values():
            require(event.wait(4), "INTAKE_CAMERA")
        self.check()

    def close(self):
        self.stop.set()
        self.pool.shutdown(wait=True)


def _timing(row, events, simulated):
    fps = row["fps"]
    require(
        type(fps) is int
        and fps in (10, 15, 25, 30)
        and (row["width"], row["height"]) in ((1920, 1080), (1280, 720))
        and 2 <= row["frames"] <= fps * MAX_SECONDS
        and 0 <= row["received_ms"] <= events["scan"]
        and events["inspection"] <= row["received_ms"] + row["duration_ms"] <= MAX_SECONDS * 1000
        and row["max_gap_ms"] * fps <= 1700,
        "INTAKE_TIMING",
    )
    if simulated:
        require(row["received_ms"] == 0 and fps == 10 and "device_sha256" not in row, "INTAKE_SIMULATED")
    else:
        span = row["last_received_ms"] - row["received_ms"]
        require(
            0 <= row["received_ms"] <= row["first_ms"] <= row["last_received_ms"] <= row["flush_ms"]
            and row["last_received_ms"] >= events["inspection"]
            and abs(span - row["duration_ms"]) <= video.OFFSET_LIMIT
            and row["max_read_ms"] <= 400
            and row["actual_fps_x100"] == round((row["frames"] - 1) * 100000 / max(1, span)) >= 90 * fps,
            "INTAKE_TIMING",
        )


class _MarkerPreview:
    """Sampling the centres of 32x64 marker cells only needs a small preview."""

    def __init__(self, frame):
        self.preview = frame.reformat(width=240, height=135, format="rgb24").to_image()

    def getpixel(self, point):
        x, y = point
        return self.preview.getpixel((x // 8, y // 8))


def _read(path, row, events, tag, keys):
    """Check every PTS and bind each still to the first top frame at or after its event."""
    index = 0
    previous = None
    gap = 0
    images = {}
    with av.open(path, format="mpegts") as media:
        require(
            len(media.streams) == len(media.streams.video) == 1
            and media.streams.video[0].cctx.name == "h264",
            "INTAKE_CODEC",
        )
        media.streams.video[0].cctx.thread_count = 1
        for frame in media.decode(video=0):
            require(
                frame.pts is not None
                and frame.time_base
                and (frame.width, frame.height) == (row["width"], row["height"])
                and index < row["frames"],
                "INTAKE_FRAME",
            )
            ms = round(frame.pts * frame.time_base * 1000)
            if previous is None:
                require(ms == 0 and frame.key_frame, "INTAKE_FRAME")
            else:
                require(ms > previous, "INTAKE_TIMING")
                gap = max(gap, ms - previous)
            previous = ms
            lo, hi = frame.reformat(width=64, height=36, format="gray").to_image().getextrema()[0]
            require(hi >= 15 and lo <= 240, "INTAKE_OCCLUDED")
            due = [key for key in keys if key not in images and events[key] <= ms + row["received_ms"]]
            if tag is not None:
                require(
                    video._marker(_MarkerPreview(frame)) == (tag, index, ms) and ms == index * 100,
                    "INTAKE_MARKER",
                )
            if due:
                image = frame.to_image()
                for key in due:
                    require(
                        0 <= ms + row["received_ms"] - events[key] <= video.OFFSET_LIMIT, "INTAKE_TIMING"
                    )
                    buf = io.BytesIO()
                    image.save(buf, format="PNG")
                    images[key] = buf.getvalue()
            index += 1
    require(
        index == row["frames"]
        and previous == row["duration_ms"]
        and row["max_gap_ms"] == gap
        and set(images) == set(keys),
        "INTAKE_READBACK",
    )
    return images


def check(out, streams, events, simulated, attempt, other, *, write=False):
    require([s["role"] for s in streams] == list(VIEWS), "INTAKE_VIEWS")
    if not simulated:
        require(streams[0]["device_sha256"] != streams[1]["device_sha256"], "INTAKE_VIEWS")
    keys = FRAMES + (("other",) if other else ())
    files = {}
    for row in streams:
        role = row["role"]
        _timing(row, events, simulated)
        path = out / (role + ".ts")
        require(
            path.name == row["file"]
            and path.is_file()
            and not path.is_symlink()
            and not path.is_junction()
            and path.stat().st_nlink == 1
            and 0 < path.stat().st_size == row["bytes"] <= MAX_SIZE
            and video._sha(path) == row["sha256"],
            "INTAKE_CLIP",
        )
        images = _read(
            path, row, events, _tag(attempt, role) if simulated else None, keys if role == "top" else ()
        )
        files[path.name] = row["sha256"]
        for name, raw in images.items():
            snap = out / (name + ".png")
            if write:
                with snap.open("xb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
            require(
                snap.is_file()
                and not snap.is_symlink()
                and not snap.is_junction()
                and snap.stat().st_nlink == 1
                and snap.stat().st_size == len(raw)
                and snap.read_bytes() == raw,
                "INTAKE_STILL",
            )
            files[snap.name] = hashlib.sha256(raw).hexdigest()
    return files

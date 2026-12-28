"""Derive a bounded, raster-only evidence view from the two approved simulator layouts.

A worker passes the bytes of a previously authenticated main camera segment. No
paths, uploaded images, user text or metadata are passed through to the output.
The fixed visibility windows below are specific to the simulation rig.
"""

import re
from fractions import Fraction
from io import BytesIO

import av
from PIL import Image, ImageDraw

from core.common import Problem, require
from pilot.appeal_render import draw_summary

MAX_SIZE = 32 * 1024 * 1024
MAX_FRAMES = 1200
MAX_DURATION = 120_000
SIZE = (320, 180)
PAGES = ((1240, 1754), (992, 1404))
BANDS = {
    # Half-open rectangles on the approved, upright 320x180 synthetic frame.
    "STANDARD": ((0, 40, 92, 132), (228, 40, 320, 132)),
    "STRICT": ((44, 48, 84, 124), (236, 48, 276, 124)),
}
FIELDS = {
    "ship_g",
    "return_g",
    "refund_only",
    "comparable",
    "positions",
    "mask",
    "mark",
    "x",
    "y",
    "note",
    "compact",
    "reference",
}


def _validate(spec, videos):
    require(isinstance(spec, dict) and FIELDS <= spec.keys(), 422, "APPEAL_SPEC")
    require(
        isinstance(videos, dict)
        and videos.keys() <= {"ship", "return"}
        and all(type(spec[k]) is bool for k in ("refund_only", "comparable", "compact"))
        and all(
            spec[k] is None or type(spec[k]) in (int, float) and 0 <= spec[k] <= 30000
            for k in ("ship_g", "return_g")
        )
        and spec["mask"] in ("STANDARD", "STRICT")
        and spec["mark"] in ("NONE", "SHIP", "SEAL", "RETURN")
        and spec["note"] in ("WEIGHT", "SEAL", "COUNT")
        and isinstance(spec["reference"], str)
        and re.fullmatch("[0-9A-F]{8}", spec["reference"])
        and isinstance(spec["positions"], (tuple, list))
        and len(spec["positions"]) == 3
        and all(type(n) is int and 0 <= n <= 100 for n in (*spec["positions"], spec["x"], spec["y"])),
        422,
        "APPEAL_SPEC",
    )


def _input(raw):
    require(type(raw) is bytes and 0 < len(raw) <= MAX_SIZE, 422, "APPEAL_VIDEO")
    ts = raw[:1] == b"G" and len(raw) % 188 == 0
    require(ts or raw[4:8] == b"ftyp", 422, "APPEAL_VIDEO")
    if ts:
        require(all(sync == 71 for sync in raw[::188]), 422, "APPEAL_VIDEO")
    else:
        # FFmpeg can otherwise accept a truncated moov or trailing bytes. These
        # simulator inputs never use fragmented MP4, open sizes or extended boxes.
        offset = 0
        kinds: list[bytes] = []
        while offset < len(raw):
            n = int.from_bytes(raw[offset : offset + 4])
            kind = raw[offset + 4 : offset + 8]
            require(
                8 <= n <= len(raw) - offset
                and len(kinds) < 16
                and kind in (b"ftyp", b"free", b"moov", b"mdat"),
                422,
                "APPEAL_VIDEO",
            )
            kinds.append(kind)
            offset += n
        require(all(kinds.count(k) == 1 for k in (b"ftyp", b"moov", b"mdat")), 422, "APPEAL_VIDEO")
    return av.open(BytesIO(raw), "r", format="mpegts" if ts else "mov")


def _frames(raw):
    """Decode without copying container metadata or trusting external media names."""
    try:
        with _input(raw) as c:
            require(len(c.streams.video) == 1, 422, "APPEAL_VIDEO")
            stream = c.streams.video[0]
            decoder = stream.cctx
            require(decoder.name == "h264" and (decoder.width, decoder.height) == SIZE, 422, "APPEAL_VIDEO")
            decoder.thread_count = 1
            first = last = None
            count = 0
            for frame in c.decode(video=0):
                count += 1
                require(
                    count <= MAX_FRAMES
                    and (frame.width, frame.height) == SIZE
                    and frame.rotation == 0
                    and not frame.is_corrupt
                    and frame.pts is not None
                    and frame.time_base is not None
                    and (count > 1 or frame.key_frame),
                    422,
                    "APPEAL_VIDEO",
                )
                if first is None:
                    first = frame.pts
                ms = round((frame.pts - first) * 1000 * frame.time_base)
                require(ms < MAX_DURATION and (last is None or ms > last), 422, "APPEAL_VIDEO")
                last = ms
                yield ms, frame
            require(count > 0 and (not stream.frames or stream.frames == count), 422, "APPEAL_VIDEO")
    except (av.FFmpegError, OSError, ValueError, OverflowError, ZeroDivisionError) as exc:
        raise Problem(422, "APPEAL_VIDEO") from exc


def _timeline(raw):
    marks = []
    tail = 0
    for ms, frame in _frames(raw):
        marks.append(ms)
        tail = round(frame.duration * 1000 * frame.time_base) if frame.duration else 100
    duration = marks[-1] + (tail or 100)
    require(0 < duration <= MAX_DURATION, 422, "APPEAL_VIDEO")
    return marks, duration


def inspect_video(raw: bytes) -> dict:
    marks, duration = _timeline(raw)
    return {"duration_ms": duration, "frames": len(marks)}


def locate(raw: bytes, positions: list[int]) -> list[dict]:
    """Choose the nearest actual presentation time. 100% maps to the final frame."""
    require(
        isinstance(positions, (list, tuple))
        and 1 <= len(positions) <= 3
        and all(type(v) is int and 0 <= v <= 100 for v in positions),
        422,
        "APPEAL_POSITION",
    )
    marks, _ = _timeline(raw)

    def nearest(p):
        idx = min(range(len(marks)), key=lambda i: abs(100 * marks[i] - marks[-1] * p))
        return dict(ms=marks[idx], frame=idx + 1)

    return [nearest(p) for p in positions]


def _encode(frames, title=""):
    buf = BytesIO()
    with av.open(buf, "w", format="mp4") as container:
        if title:
            container.metadata["title"] = title
        stream = container.add_stream("libx264", rate=10)
        stream.cctx.width, stream.cctx.height = SIZE
        stream.cctx.pix_fmt = "yuv420p"
        stream.cctx.thread_count = 1
        stream.cctx.time_base = Fraction(1, 1000)
        stream.cctx.options = {
            "preset": "veryfast",
            "crf": "17",
            "x264-params": "keyint=10:bframes=0:scenecut=0",
        }
        for ms, image in frames:
            frame = av.VideoFrame.from_image(image)
            frame.pts = ms
            frame.time_base = Fraction(1, 1000)
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode(None):
            container.mux(packet)
    return buf.getvalue()


def _mask(image, mode):
    out = Image.new("RGB", SIZE, "#1b303b")
    for box in BANDS[mode]:
        out.paste(image.crop(box).convert("RGB"), box)
    # Mark the discarded area without retaining any original pixels or image metadata.
    pen = ImageDraw.Draw(out)
    pen.rounded_rectangle((149, 81, 170, 97), radius=3, outline="#a7c4c0", width=2)
    pen.arc((152, 71, 167, 91), 180, 360, fill="#a7c4c0", width=2)
    pen.ellipse((158, 86, 161, 90), fill="#a7c4c0")
    return out


def _png(image, compact=False):
    buf = BytesIO()
    image.save(buf, "PNG", compress_level=9 if compact else 6)
    return buf.getvalue()


def pdf(raw_png: bytes) -> bytes:
    require(type(raw_png) is bytes and len(raw_png) <= MAX_SIZE, 422, "APPEAL_PAGE")
    with Image.open(BytesIO(raw_png), formats=["PNG"]) as src:
        require(
            src.mode == "RGB" and src.size in PAGES and getattr(src, "n_frames", 1) == 1, 422, "APPEAL_PAGE"
        )
        page = Image.new("RGB", src.size)
        page.paste(src)
    out = BytesIO()
    small = page.size == PAGES[1]
    page.save(
        out,
        "PDF",
        resolution=120 if small else 150,
        title=None,
        creationDate=None,
        modDate=None,
        quality=88 if small else 94,
    )
    return out.getvalue()


def render(spec: dict, videos: dict[str, bytes]) -> dict[str, bytes]:
    _validate(spec, videos)
    files = {}
    shots = {}
    for side, keys, positions in [
        ("ship", ("ship", "seal"), spec["positions"][:2]),
        ("return", ("return",), spec["positions"][2:]),
    ]:
        if side not in videos or (side == "return" and spec["refund_only"]):
            continue
        raw = videos[side]
        anchors = locate(raw, positions)

        def cleaned(raw=raw, keys=keys, anchors=anchors):
            for number, (ms, frame) in enumerate(_frames(raw), 1):
                clean = _mask(frame.to_image(), spec["mask"])
                for slot, anchor in zip(keys, anchors, strict=True):
                    if anchor["frame"] == number:
                        require(anchor["ms"] == ms, 409, "APPEAL_FRAME")
                        files[slot + ".png"] = _png(clean)
                        shots[slot] = (clean, anchor)
                yield ms, clean

        files[side + ".mp4"] = _encode(cleaned())
        require(all(k in shots for k in keys), 409, "APPEAL_FRAME")
    summary = draw_summary(spec, shots)
    files["summary.png"] = _png(summary, spec["compact"])
    files["summary.pdf"] = pdf(files["summary.png"])
    return files


def _demo_frame(side, i):
    # Labels move within a known lane; the closed and opened cartons differ visibly.
    im = Image.new("RGB", SIZE, "#688985")
    g = ImageDraw.Draw(im)
    g.rectangle((0, 0, 320, 34), fill="#123043")
    g.text((9, 9), "FIXTURE / MOCK-PRIVATE-042 / " + side, fill="white")
    g.rounded_rectangle((12, 37, 308, 147), radius=7, fill="#37544f")
    g.rounded_rectangle((16, 34, 304, 142), radius=5, fill="#c0874e")
    g.rectangle((19, 36, 300, 133), fill="#ecbc80", outline="#ffd991", width=2)
    # A synthetic opening/closing sequence on the same 10 fps timebase as the rig.
    cover = max(0, min(70, (i - 9) * 6 if side == "ship" else (20 - i) * 7))
    for x in (23, 227):
        g.rectangle((x, 39, x + 70, 131), fill="#594b35")
        for j in range(3):
            for k in range(2):
                a = x + 6 + 32 * k
                b = 41 + 30 * j
                g.ellipse((a, b, a + 27, b + 27), fill="#6c4918")
                g.ellipse((a + 1, b + 1, a + 26, b + 24), fill="#e58931" if (j + k) % 2 else "#f4ae39")
                g.ellipse((a + 5, b + 4, a + 12, b + 8), fill="#ffd684")
                g.ellipse((a + 12, b + 2, a + 22, b + 6), fill="#3e673d")
        if cover:
            g.rectangle((x, 39, x + cover, 131), fill="#dcaa73", outline="#a5734b")
            if cover > 48:
                g.rectangle((x, 78, x + cover, 92), fill="#ffddab")
                g.line((x, 85, x + cover, 85), fill="#ab7950")
    x = 108 + i % 16
    y = 49 + (i * 3) % 15
    g.rectangle((x, y, x + 88, y + 58), fill="#fafaf1")
    g.text((x + 3, y + 4), "MOCK PRIVATE", fill="black")
    g.text((x + 3, y + 18), "LABEL 042", fill="black")
    for j in range(26):
        g.rectangle((x + 5 + 3 * j, y + 35, x + 5 + 3 * j + j % 2, y + 51), fill="black")
    g.text((14, 157), "SIMULATED • SOURCE-ONLY", fill="white")
    return im


def demo_video(side: str) -> bytes:
    require(side in ("ship", "return"), 422, "APPEAL_SIDE")
    return _encode(((i * 100, _demo_frame(side, i)) for i in range(30)), "MOCK-PRIVATE-042")

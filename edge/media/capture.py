"""Synthetic dual camera. Every session starts a fresh libx264 encoder, never a copied GOP."""

import time
from contextlib import ExitStack
from fractions import Fraction
from threading import local
from uuid import uuid4

import av
from PIL import Image, ImageDraw, ImageFont

_fonts = local()


def _font(size):
    # Keep FreeType faces private to each capture thread.
    if not hasattr(_fonts, "faces"):
        _fonts.faces = {}
    if size not in _fonts.faces:
        _fonts.faces[size] = ImageFont.load_default(size=size)
    return _fonts.faces[size]


def tick():
    return time.monotonic_ns() // 1000000


def image(label, view, seq, token=""):
    canvas = Image.new("RGB", (320, 180), "#182f42")
    draw = ImageDraw.Draw(canvas)
    color = "#f4472f" if label == "A" else "#2474ee"
    draw.rectangle((0, 0, 31, 31), fill=color)
    draw.text(
        (44, 11),
        "SIM   /   " + view.upper() + "   /   " + token[:8],
        font=_font(16),
        fill="white",
    )
    draw.rounded_rectangle((16, 44, 304, 159), radius=6, fill="#d5af83")
    draw.rectangle((115, 48, 205, 155), fill="white")
    draw.text((160, 98), label, font=_font(90), fill=color, anchor="mm")
    draw.text((226, 102), f"{seq:05d}", font=_font(18), fill="#493529")
    draw.rectangle((16, 167, 16 + seq % 288, 172), fill="#55dfbd")
    return canvas


class Clip:
    def __init__(self, path, view, gop=10, live=False):
        self.path = path
        self.view = view
        self.n = 0
        self.closed = False
        self.container = av.open(
            str(path), "w", format="mpegts", options={"flush_packets": "1", "mpegts_copyts": "1"}
        )
        self.stream = self.container.add_stream("libx264", rate=10)
        self.stream.cctx.width = 320
        self.stream.cctx.height = 180
        self.stream.cctx.pix_fmt = "yuv420p"
        self.live = live
        if live:
            self.stream.codec_context.time_base = Fraction(1, 1000)
        self.stream.codec_context.thread_count = 1
        self.stream.cctx.options = {
            "preset": "ultrafast",
            "tune": "zerolatency",
            "x264-params": f"keyint={gop}:min-keyint={gop}:scenecut=0:bframes=0",
        }
        self.stream.codec_context.open()

    def __enter__(self):
        return self

    def append(self, label, token=""):
        return self.write(image(label, self.view, self.n, token))

    def write(self, im, pts_ms=None):
        self.latest = im
        f = av.VideoFrame.from_image(self.latest)
        f.pts = self.n if pts_ms is None else pts_ms
        f.time_base = Fraction(1, 1000 if self.live else 10)
        for packet in self.stream.encode(f):
            self.container.mux(packet)
        self.n += 1
        size = self.path.stat().st_size
        if size <= 0:
            raise OSError("NO_OUTPUT")
        return size

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                for packet in self.stream.encode(None):
                    self.container.mux(packet)
            finally:
                self.container.close()

    def __exit__(self, *exc):
        self.close()


def record_trial(folder, label, channels, warm, frames=4):
    from edge.media.probe import inspect_clip

    key = uuid4().hex
    with ExitStack() as stack:

        def create():
            return [
                stack.enter_context(Clip(folder / (key + "-" + view + ".ts"), view))
                for view in ("top", "side")[:channels]
            ]

        clips = create() if warm else []
        from edge.devices.scanner import Scanner

        code = Scanner().feed(label.encode() + bytes([13, 10]))
        t0 = time.perf_counter_ns() / 1e6
        if code != [label]:
            raise ValueError("scan")
        if not warm:
            clips = create()
        first = time.perf_counter_ns() / 1e6
        for c in clips:
            c.append(label, key)
        t1 = time.perf_counter_ns() / 1e6
        for _ in range(frames - 1):
            for c in clips:
                c.append(label, key)
    results = [inspect_clip(c.path, label) for c in clips]
    if any(r["frames"] != frames for r in results):
        raise ValueError("frame count")
    return dict(t0=t0, first_ms=first, t1=t1, latency_ms=round(t1 - t0, 3), clips=results)

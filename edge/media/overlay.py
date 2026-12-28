"""FFmpeg overlays a session-local RGBA glyph layer on each captured frame."""

import os
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from zoneinfo import ZoneInfo

import av
from av.filter import Graph
from PIL import Image, ImageDraw, ImageFont


class Overlay:
    def __init__(self, token, view):
        self.token = token[:8]
        self.view = view
        font = Path(os.getenv("P1_FONT", "C:/Windows/Fonts/msyh.ttc"))
        self.font = ImageFont.truetype(str(font), 14) if font.is_file() else ImageFont.load_default(size=14)
        self.chinese = font.is_file()
        self.zone = ZoneInfo("Asia/Shanghai")
        self.graph = Graph()
        self.graph.threads = 1
        self.inp = self.graph.add_buffer(
            width=320, height=180, format="rgb24", time_base=Fraction(1, 10), name="raw"
        )
        self.mark = self.graph.add_buffer(
            width=320, height=180, format="rgba", time_base=Fraction(1, 10), name="stamp"
        )
        blend = self.graph.add("overlay", "format=rgb")
        self.out = self.graph.add("buffersink")
        self.inp.link_to(blend, 0, 0)
        self.mark.link_to(blend, 0, 1)
        blend.link_to(self.out)
        self.graph.configure()

    def render(self, image, n, stamp, status):
        state, v = status
        local = datetime.fromisoformat(stamp).astimezone(self.zone)
        label = (
            dict(LOCK="已锁", LOST="失联", DYNAMIC="动态", WAIT="待称")[state] if self.chinese else state
        )
        msg = label + ("" if v is None else f" {v:g} g")
        layer = Image.new("RGBA", image.size)
        pen = ImageDraw.Draw(layer)
        pen.rectangle((0, 137, 319, 179), fill=(8, 25, 39, 228))
        pen.text((9, 138), f"{self.token}   {self.view.upper()}   {msg}", font=self.font, fill="#80f7cb")
        pen.text(
            (9, 157),
            local.strftime("%Y-%m-%d %H:%M:%S.") + f"{local.microsecond // 1000:03d} +08:00",
            font=self.font,
            fill="white",
        )
        pen.ellipse((299, 142, 311, 154), fill="white" if state == "LOCK" else "black")
        for src, im in ((self.inp, image), (self.mark, layer)):
            if im.mode == "RGBA":
                f = av.VideoFrame(im.width, im.height, "rgba")
                f.planes[0].update(im.tobytes())
            else:
                f = av.VideoFrame.from_image(im)
            f.pts = n
            f.time_base = Fraction(1, 10)
            src.push(f)
        result = self.out.pull()
        if not isinstance(result, av.VideoFrame):
            raise ValueError("overlay returned non-video")
        return result.to_image()

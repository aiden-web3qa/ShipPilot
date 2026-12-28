"""Generate a pair of synchronized, clearly simulated station proof clips.

No capture device, OS font, network location or local media source is read.
A shipping carton closes and is sealed. The return pass shows the reverse.
"""

import re
from fractions import Fraction
from io import BytesIO

import av
from PIL import Image, ImageDraw, ImageFont

from core.common import require
from pilot.fleet_model import PARCEL, STATIONS

SIZE = (512, 288)
FPS = 10
COUNT = 30
TIMEBASE = Fraction(1, FPS)
INK = "#112833"
PLATFORM = "#9cbdba"
KRAFT = "#dfac71"
EDGE = "#845029"
TAPE = "#12675e"


def _slab(g):
    g.rounded_rectangle((79, 49, 436, 221), radius=13, fill="#668788")
    g.rounded_rectangle((76, 45, 433, 217), radius=13, fill=PLATFORM, outline="#e6f1ec", width=2)
    for x in (90, 418):
        for y in (59, 203):
            g.ellipse((x - 3, y - 3, x + 3, y + 3), fill="#5e807f")


def _top(g):
    _slab(g)
    g.rounded_rectangle((139, 56, 375, 210), radius=5, fill="#719390")
    g.rectangle((136, 54, 373, 207), fill=KRAFT, outline=EDGE, width=2)
    g.rectangle((142, 60, 367, 201), fill="#894e32", outline="#fdce92", width=2)
    # Two rows of fruit in molded sleeves viewed from above.
    for y in (97, 164):
        for x in (181, 254, 327):
            g.ellipse((x - 33, y - 33, x + 33, y + 33), fill="#ffdfaf", outline="#e8b672", width=3)
            g.ellipse((x - 28, y - 28, x + 28, y + 28), fill="#bb5d26")
            g.ellipse((x - 28, y - 28, x + 26, y + 25), fill="#f68e2e", outline="#ffb239", width=2)
            g.arc((x - 22, y - 22, x + 22, y + 22), 182, 252, fill="#ffcf7d", width=3)
            g.ellipse((x - 2, y - 3, x + 5, y + 4), fill="#875023")
            g.ellipse((x + 1, y - 8, x + 16, y - 1), fill="#427347")


def _side(g, small):
    g.rectangle((0, 145, 511, 229), fill="#aecfcb")
    g.rectangle((109, 172, 399, 215), fill="#6f8588")
    g.rounded_rectangle((101, 166, 409, 213), radius=6, fill="#506c70")
    g.rounded_rectangle((87, 160, 423, 174), radius=4, fill=PLATFORM, outline="#edf6f0", width=2)
    g.rounded_rectangle((204, 178, 307, 208), radius=5, fill=INK)
    g.text((255, 193), "1800 g", font=small, anchor="mm", fill="#bcf5b4")
    for x in (128, 140, 152):
        g.ellipse((x, 190, x + 5, 195), fill="#a4f0cd")
    g.rectangle((151, 99, 359, 160), fill="#cc915c", outline=EDGE, width=2)
    g.rectangle((155, 103, 355, 155), fill=KRAFT)
    g.rectangle((291, 113, 343, 143), fill="#fff2da")
    for x in range(297, 338, 5):
        g.rectangle((x, 119, x + 1, 136), fill=INK)
    for x in (174, 187):
        g.line((x, 120, x, 138), fill=EDGE, width=2)
        g.line([(x - 4, 124), (x, 119), (x + 4, 124)], fill=EDGE, width=2)
    g.line((166, 141, 194, 141), fill=EDGE, width=2)


def _fold(g, view, step):
    # Flaps share the same closure progress, but project differently from the side.
    for i, direction in enumerate((1, -1)):
        progress = min(1, max(0, (step - 2 - i * 5) / 12))
        shade = ("#e6b77d", "#dca265")[i]
        if view == "top":
            pivot = (137, 372)[i]
            tip = pivot + direction * round(progress * 117)
            g.rectangle((min(tip, pivot), 55, max(tip, pivot), 206), fill=shade, outline=EDGE)
        else:
            pivot = (151, 359)[i]
            tip = pivot + direction * round(progress * 104)
            height = round((1 - progress) * 52)
            g.line((pivot, 98, tip, 98 - height), fill=EDGE, width=8)
            g.line((pivot, 96, tip, 96 - height), fill=shade, width=5)
    if step >= 20:
        length = (step - 19) / 10
        if view == "top":
            g.rectangle((241, 55, 269, 55 + round(length * 151)), fill=TAPE)
            g.line((245, 55, 245, 55 + round(length * 151)), fill="#4c9488", width=2)
        else:
            g.rectangle((243, 94, 267, 94 + round(33 * length)), fill=TAPE)


def _background(station, parcel, job, at, view):
    image = Image.new("RGB", SIZE, INK)
    g = ImageDraw.Draw(image)
    normal = ImageFont.load_default(size=16)
    small = ImageFont.load_default(size=13)
    g.rectangle((0, 34, 511, 229), fill="#d0e1de")
    if view == "top":
        _top(g)
    else:
        _side(g, normal)
    g.rounded_rectangle((12, 6, 57, 27), radius=4, fill="#ffcf78")
    g.text((35, 16), "SIM", anchor="mm", font=normal, fill=INK)
    g.text((72, 16), station, anchor="lm", font=normal, fill="white")
    g.text((162, 16), STATIONS[station], anchor="lm", font=normal, fill="#a9ebd3")
    g.text((268, 16), view.upper(), anchor="lm", font=normal, fill="white")
    g.text((341, 16), "1800 g", anchor="lm", font=normal, fill="#a9ebd3")
    for size in range(17, 8, -1):
        label = ImageFont.load_default(size=size)
        if g.textlength(parcel, font=label) <= 484:
            break
    g.text((14, 248), parcel, anchor="lm", font=label, fill="white")
    g.text((14, 271), f"JOB  {job[:12]}     /     UTC  {at}", anchor="lm", font=small, fill="#b7d2d8")
    return image, normal


def _encode(station, parcel, job, at, view):
    background, font = _background(station, parcel, job, at, view)
    output = BytesIO()
    with av.open(output, "w", format="mp4") as media:
        media.metadata["title"] = f"SIM {station} {parcel} {job} {at} {view}"
        stream = media.add_stream("libx264", rate=FPS)
        codec = stream.codec_context
        codec.width, codec.height = SIZE
        codec.pix_fmt = "yuv420p"
        codec.thread_count = 1
        codec.time_base = TIMEBASE
        codec.options = {"preset": "veryfast", "crf": "21", "x264-params": "keyint=30:bframes=0:scenecut=0"}
        for index in range(COUNT):
            image = background.copy()
            g = ImageDraw.Draw(image)
            step = index if STATIONS[station] == "SHIP" else COUNT - 1 - index
            _fold(g, view, step)
            g.text((499, 16), f"{index + 1:02}/30", anchor="rm", font=font, fill="white")
            g.rectangle((0, 230, (index + 1) * 512 // COUNT - 1, 232), fill="#66d8b3")
            frame = av.VideoFrame.from_image(image)
            frame.pts = index
            frame.time_base = TIMEBASE
            for packet in stream.encode(frame):
                media.mux(packet)
        for packet in stream.encode(None):
            media.mux(packet)
    raw = output.getvalue()
    require(0 < len(raw) < 256 * 1024, 409, "NET_PROOF")
    return raw


def clips(station: str, parcel: str, job: str, at: int) -> dict[str, bytes]:
    """Return two 3-second H.264/MP4 examples, each with 30 presentations."""
    require(
        isinstance(station, str)
        and station in STATIONS
        and isinstance(parcel, str)
        and PARCEL.fullmatch(parcel)
        and isinstance(job, str)
        and re.fullmatch("[0-9a-f]{32}", job)
        and type(at) is int
        and 0 < at < 2**53,
        422,
        "FIELDS",
    )
    return {view: _encode(station, parcel, job, at, view) for view in ("top", "side")}

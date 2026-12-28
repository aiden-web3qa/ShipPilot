"""Reproducible local baseline: fixed color projections over a confirmed product crop."""

from __future__ import annotations

import math
import random
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from time import perf_counter

from PIL import Image, ImageDraw, ImageOps, ImageStat

from core.common import Problem, digest, require

BOX = (0.25, 0.125, 0.75, 0.875)
MATRIX = ((1, 0, 0), (0, 1, 0), (0, 0, 1), (1.5, -1.5, 0))
SPEC = dict(
    model="fixed-rgb-opponent-v1",
    weights_sha256=digest(MATRIX),
    input=[8, 16],
    orientation="EXIF_TRANSPOSE",
    preprocess="center-128-bilinear-v1",
    crop="confirmed-box-v1",
    dimensions=512,
    color="RGB",
    normalization="L2",
)
SPACE = digest(SPEC)
MAX_PIXELS = 10_000_000


def jpeg(im):
    out = BytesIO()
    im.save(out, "JPEG", quality=90, subsampling=0)
    return out.getvalue()


def decode(raw):
    require(isinstance(raw, bytes) and 0 < len(raw) <= 8 * 1024**2, 422, "VISION_SIZE")
    try:
        with Image.open(BytesIO(raw)) as src:
            require(
                src.format in ("JPEG", "PNG", "WEBP")
                and src.width * src.height <= MAX_PIXELS
                and getattr(src, "n_frames", 1) == 1,
                422,
                "VISION_FORMAT",
            )
            return ImageOps.exif_transpose(src).convert("RGB")
    except (ValueError, OSError, Image.DecompressionBombError, OverflowError) as exc:
        raise Problem(422, "VISION_DECODE") from exc


def bounds(im, box):
    require(
        isinstance(box, (list, tuple))
        and len(box) == 4
        and all(type(i) in (float, int) and math.isfinite(i) and 0 <= i <= 1 for i in box),
        422,
        "VISION_REGION",
    )
    x1, y1, x2, y2 = [round(v * size) for v, size in zip(box, (*im.size, *im.size), strict=True)]
    require(x2 > x1 and y2 > y1, 422, "VISION_REGION")
    return x1, y1, x2, y2


def quality(im, box):
    region = im.crop(bounds(im, box))
    if min(region.size) < 56 or region.width * region.height < im.width * im.height * 0.06:
        return "商品区域过小"
    gray = region.resize((64, 64)).convert("L")
    hist = gray.histogram()
    if sum(hist[248:]) > len(gray.tobytes()) * 0.13:
        return "反光或过曝"
    if sum(hist[:18]) > len(gray.tobytes()) * 0.3:
        return "光照过暗"
    if ImageStat.Stat(gray).stddev[0] < 6:
        return "主体轮廓不清或被遮挡"
    return None


def normalize(v):
    require(
        len(v) == 512 and all(isinstance(t, (float, int)) and math.isfinite(t) for t in v),
        422,
        "VISION_DIMENSION",
    )
    length = math.hypot(*v)
    require(math.isfinite(length) and length > 0, 422, "VISION_EMPTY_VECTOR")
    return [x / length for x in v]


def cosine(a, b):
    return max(-1.0, min(1.0, math.sumprod(normalize(a), normalize(b))))


def encode(im, box, mode="crop"):
    """A segmentation ablation is confined to the synthetic validation set."""
    require(mode in ("crop", "whole", "segment"), 422, "ENCODER_MODE")
    region = im if mode == "whole" else im.crop(bounds(im, box))
    if mode == "segment":
        mask = Image.new("L", region.size)
        ImageDraw.Draw(mask).ellipse((0, 0, region.width - 1, region.height - 1), fill=255)
        region = Image.composite(region, Image.new("RGB", region.size, "#808080"), mask)
    pixels = region.resize((8, 16), resample=Image.Resampling.BILINEAR).tobytes()
    vect: list[float] = []
    for i in range(0, len(pixels), 3):
        color = [v - 128 for v in pixels[i : i + 3]]
        vect.extend(math.sumprod(color, row) for row in MATRIX)
    return normalize(vect)


def flat_photo():
    return jpeg(Image.new("RGB", (320, 256), "white"))


@lru_cache(maxsize=64)
def photo(seed=0, other=False, light=1.0):
    """Synthetic packing fixture with a shared timber tabletop and color control strip."""
    rand = random.Random(seed)
    im = Image.new("RGB", (640, 480), (213, 190, 157))
    draw = ImageDraw.Draw(im)
    for y0 in range(0, 480, 4):
        value = 204 + int(8 * math.sin(y0 * 0.23))
        draw.line([(0, y0), (640, y0)], fill=(value, value - 23, value - 55), width=3)
    for y0 in (76, 230, 398):
        draw.line([(0, y0), (640, y0)], fill=(159, 124, 101), width=3)
    draw.rounded_rectangle((34, 40, 83, 215), radius=6, fill="#f9f8f6")
    for i, swatch in enumerate(["#212126", "#e3d6bf", "#d85d4f", "#549368", "#3660a1"]):
        draw.rectangle((43, 49 + i * 32, 73, 77 + i * 32), fill=swatch)

    def shade(color, k):
        return tuple(min(255, max(0, int(t * k * light))) for t in color)

    rx = rand.randint(129, 147)
    ry = rand.randint(127, 145)
    cx = 320 + rand.randint(-8, 8)
    cy = 243 + rand.randint(-7, 7)
    color = (
        (77, 139 + rand.randint(0, 24), 49)
        if other
        else (228 + rand.randint(0, 16), 110 + rand.randint(-17, 23), 31 + rand.randint(-7, 8))
    )
    draw.ellipse((cx - rx + 7, cy - ry + 14, cx + rx + 9, cy + ry + 14), fill="#af8664")
    for r in range(100, 0, -1):
        r0 = (100 - r) / 100
        x = cx - r0 * rx * 0.34
        y = cy - r0 * ry * 0.41
        draw.ellipse(
            (x - rx * r / 100, y - ry * r / 100, x + rx * r / 100, y + ry * r / 100),
            fill=shade(color, 0.64 + 0.62 * r0**0.6),
        )
    for _ in range(550):
        t = rand.uniform(0, 2 * math.pi)
        s = 0.97 * math.sqrt(rand.random())
        x = cx + s * rx * math.cos(t)
        y = cy + s * ry * math.sin(t)
        draw.ellipse((x, y, x + 1, y + 1), fill=shade(color, rand.uniform(0.65, 1.08)))
    draw.ellipse((cx - 12, cy - 83, cx + 10, cy - 59), fill="#846027")
    draw.polygon(
        [(cx, cy - 71), (cx + 21, cy - 102), (cx + 70, cy - 107), (cx + 42, cy - 79)], fill="#3a743b"
    )
    draw.line([(cx, cy - 70), (cx + 60, cy - 102)], fill="#79a649", width=2)
    return jpeg(im)


def demo_photo():
    return photo(53)


def strata():
    """Diagnostic contrasts only, never a decision threshold for a case."""
    rows = []
    for mode in ("whole", "crop", "segment"):
        target = encode(decode(photo(2)), BOX, mode)
        for condition, light in (("dim", 0.65), ("neutral", 1.0), ("bright", 1.34)):
            stats: dict = dict(
                mode=mode,
                light=condition,
                n=0,
                nonmatch=0,
                match=0,
                rejected=0,
                false_match=0,
                miss=0,
                diagnostic_score=0.85,
                ms=[],
                raw=[],
            )
            for seed in [13, 14, 15, 16]:
                for wrong in [True, False]:
                    start = perf_counter()
                    image = decode(photo(seed, wrong, light))
                    stats["n"] += 1
                    if quality(image, BOX):
                        stats["rejected"] += 1
                    else:
                        c = cosine(target, encode(image, BOX, mode))
                        yes = (c + 1) / 2 >= stats["diagnostic_score"]
                        stats["nonmatch" if wrong else "match"] += 1
                        stats["false_match"] += int(yes and wrong)
                        stats["miss"] += int(not yes and not wrong)
                        stats["raw"].append(dict(seed=seed, other=wrong, cosine=round(c, 6)))
                    stats["ms"].append(round((perf_counter() - start) * 1000, 3))
            for k, x, n in (
                ("false_match_rate", "false_match", "nonmatch"),
                ("miss_rate", "miss", "match"),
                ("reject_rate", "rejected", "n"),
            ):
                stats[k] = stats[x] / stats[n] if stats[n] else None
            rows.append(stats)
    return rows


def checksum(raw):
    return sha256(raw).hexdigest()

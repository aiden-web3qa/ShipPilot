"""Fixed-station recognition for controlled synthetic labels.

This fixture contains no labels in image metadata. Code 39 and printed characters are
read independently from the pixels. Its registration marks and face are lab-specific.
The injectable Paddle adapter requires an explicitly supplied, approved local model.
"""

from __future__ import annotations

import base64
from functools import lru_cache
from io import BytesIO
from itertools import groupby
from math import isfinite
from string import ascii_uppercase, digits
from time import perf_counter
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

MODEL_VERSION = "LAB-C39-GLYPH-1"
FORMAT_VERSION = "LAB-FORMAT-1"
# Content is restricted to the subset printed by the demo carrier and seal supplier.
ALLOWED = digits + ascii_uppercase + "-"
ROWS = {"tracking": 12, "seal": 386}
X0 = 56
SLOT = 24
MAX_LEN = 14
BAR_H = 32
CHAR_H = 36
FONT_SIZE = 26


def _patterns():
    """Narrow = 1, wide = 3. Within each group, two of five bars are wide."""
    pairs = ((0, 4), (1, 4), (0, 1), (2, 4), (0, 2), (1, 2), (3, 4), (0, 3), (1, 3), (2, 3))
    codes = {}
    for group, gap in [("1234567890", 1), ("ABCDEFGHIJ", 2), ("KLMNOPQRST", 3), ("UVWXYZ-. *", 0)]:
        for char, bars in zip(group, pairs, strict=True):
            codes[char] = tuple(3 if i in (bars[0] * 2, bars[1] * 2, gap * 2 + 1) else 1 for i in range(9))
    return codes


PATTERNS = _patterns()
REVERSE = {pattern: c for c, pattern in PATTERNS.items()}


def _bars(draw, top, text):
    x = X0
    for char in "*" + text + "*":
        for i, width in enumerate(PATTERNS[char]):
            if i % 2 == 0:
                draw.rectangle((x, top, x + 2 * width - 1, top + BAR_H - 1), fill="black")
            x += 2 * width
        x += 2


def _barcode(image):
    rows = []
    # Reject missing quiet zones, malformed start/stop, nonuniform bar widths and
    # rows that disagree. Never infer missing digits from the reference.
    for y in [6, 16, 26]:
        line = image.crop((0, y, image.width, y + 1)).convert("L").tobytes()
        runs = [(black, len(list(run))) for black, run in groupby(line, lambda p: p < 124)]
        if len(runs) < 31 or runs[0][0] or runs[-1][0] or min(runs[0][1], runs[-1][1]) < 18:
            return None
        units = [1 if w == 2 else 3 if w == 6 else 0 for _, w in runs[1:-1]]
        if not all(units) or (len(units) + 1) % 10 or any(v != 1 for v in units[9::10]):
            return None
        chars = "".join(REVERSE.get(tuple(units[i : i + 9]), "?") for i in range(0, len(units), 10))
        if chars[0] != "*" or chars[-1] != "*" or any(c not in ALLOWED for c in chars[1:-1]):
            return None
        rows.append(chars[1:-1])
    return rows[0] if rows[0] and len(set(rows)) == 1 else None


@lru_cache(maxsize=48)
def _glyph(char):
    mark = Image.new("L", (SLOT, CHAR_H), 255)
    font = ImageFont.load_default(size=FONT_SIZE)
    draw = ImageDraw.Draw(mark)
    draw.text((SLOT // 2, CHAR_H // 2), char, font=font, anchor="mm", fill=0)
    return mark


@lru_cache(maxsize=1)
def _alphabet():
    return {char: _glyph(char).point(lambda x: 255 if x < 128 else 0) for char in ALLOWED}


def _printed_line(image):
    # Each character is independently compared against all permitted glyphs.
    # Use a binary foreground intersection-over-union confidence, not a probability.
    strip = image.convert("L").point(lambda x: 255 if x < 128 else 0)
    seen = []
    confidence = 1.0
    for start in range(0, MAX_LEN * SLOT, SLOT):
        part = strip.crop((start, 0, start + SLOT, CHAR_H))
        if not part.getbbox():
            if strip.crop((start, 0, strip.width, CHAR_H)).getbbox():
                return None, 0.0
            break
        ranked = []
        for char, reference in _alphabet().items():
            overlap = ImageChops.darker(part, reference).histogram()[255]
            union = ImageChops.lighter(part, reference).histogram()[255]
            ranked.append((overlap / max(1, union), char))
        ranked.sort(reverse=True)
        best, char = ranked[0]
        if best - ranked[1][0] < 0.03:
            best = min(0.5, best)
        confidence = min(best, confidence)
        seen.append(char)
    return ("".join(seen), confidence) if seen else (None, 0.0)


def _jpeg(image):
    with BytesIO() as f:
        image.save(f, "JPEG", quality=95, subsampling=0)
        return f.getvalue()


def label_photo(tracking: str, seal: str, *, text: str | None = None, defect: str = "") -> bytes:
    """Create a pair of synthetic labels on a 640 by 480 inspection view."""
    for code in (tracking, seal, text if text is not None else tracking):
        if not 1 <= len(code) <= MAX_LEN or any(c not in ALLOWED for c in code):
            raise ValueError("unsupported synthetic code")
    img = Image.new("RGB", (640, 480), "#e6e3d8")
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((92, 110, 548, 370), 18, fill="#b47e4f", outline="#764f32", width=5)
    d.rounded_rectangle((104, 122, 536, 358), 12, fill="#efce9f", outline="#875e34", width=3)
    for i, (cx, cy) in enumerate(
        ((172, 181), (271, 181), (370, 181), (469, 181), (172, 292), (271, 292), (370, 292), (469, 292))
    ):
        d.ellipse((cx - 41, cy - 33, cx + 44, cy + 47), fill="#c59362")
        d.ellipse((cx - 44, cy - 40, cx + 41, cy + 40), fill=["#bc452a", "#c15436", "#a73321"][i % 3])
        d.ellipse((cx - 37, cy - 36, cx + 32, cy + 28), fill=["#e65b36", "#f37540", "#d7482c"][i % 3])
        d.ellipse((cx - 27, cy - 23, cx - 15, cy - 11), fill="#ffac78")
        d.line((cx, cy - 28, cx + 6, cy - 45), fill="#66432b", width=4)
        d.ellipse((cx + 3, cy - 46, cx + 24, cy - 34), fill="#61863b")
    for name, code in [("tracking", tracking), ("seal", seal)]:
        top = ROWS[name]
        d.rounded_rectangle((15, top - 6, 625, top + 80), 8, fill="white")
        _bars(d, top, code)
        raw = text if text and name == "tracking" else code
        for j, char in enumerate(raw):
            img.paste(_glyph(char), (X0 + SLOT * j, top + 36))
        d.text(
            (584, top + 53),
            "IN" if name == "tracking" else "SEAL",
            font=ImageFont.load_default(size=17),
            fill="#335d66",
            anchor="mm",
        )
        for x in (23, 606):
            d.rectangle((x, top + 1, x + 10, top + 11), fill="black")
        d.rectangle((23, top + 60, 33, top + 70), fill="black")
    if defect == "blur":
        img = img.filter(ImageFilter.GaussianBlur(radius=3.5))
    if defect == "glare":
        d.ellipse((92, -16, 154, 125), fill="#ffffff")
    if defect == "flipped":
        img = img.transpose(Image.Transpose.ROTATE_180)
    return _jpeg(img)


def demo_photo(scenario: str = "match") -> bytes:
    if scenario not in {"match", "mismatch", "uncertain", "blur", "glare", "flipped", "leading"}:
        raise ValueError("unknown scan scenario")
    return label_photo(
        "000086" if scenario == "leading" else "IN-9016",
        "F-29" if scenario == "mismatch" else "F-28",
        text="IN-901G" if scenario == "uncertain" else None,
        defect=scenario,
    )


class PaddleLineReader:
    """Supply a locally loaded paddleocr.TextRecognition and bind its version at call time."""

    def __init__(self, engine):
        self.engine = engine

    def __call__(self, image):
        import numpy as np

        pixels = np.asarray(image.convert("RGB"))[:, :, ::-1].copy()
        lines = list(self.engine.predict(input=pixels))
        if len(lines) != 1:
            return None, 0.0
        line = lines[0]
        values = line.get("res", line)
        return values["rec_text"], float(values["rec_score"])


def _normal(text, rule):
    # The two local carrier contracts are deliberately different. Unknown formats
    # cannot be compared by falling back to the more permissive one.
    if not isinstance(text, str) or not text.strip() or len(text) > 64:
        return None
    if rule == "DEMO":
        text = text.replace("-", "").replace(" ", "")
    elif rule not in {"FIXED", "SEAL"}:
        return None
    if not text or any(c not in ALLOWED for c in text):
        return None
    return text


def _decision(row, expected, rule):
    values = [_normal(x, rule) for x in expected]
    bar, raw = row["barcode"], row["raw"]
    barcode, text = _normal(bar, rule), _normal(raw, rule)
    if rule not in {"DEMO", "FIXED", "SEAL"}:
        return "承运商格式待核实，请人工对照"
    if bar and raw and bar != raw:
        return "条码与文字不同，请逐字核对"
    if not raw or not bar:
        return "条码或文字不完整，请调整光源并补拍"
    if not text or row["confidence"] < 0.85:
        return "格式或文字置信度不足，请看图核对"
    row["value"] = bar
    if not expected or None in values:
        return "没有可确认的预期编号"
    if barcode in values:
        row["matched"] = True
        return "条码、文字和预期编号一致"
    # Compare a pair only to flag a confusable glyph. Do not write back a substitution.
    for original, value in zip(expected, values, strict=True):
        if value and len(value) == len(text):
            differences = [{a, b} for a, b in zip(value, text, strict=True) if a != b]
            if differences and all(chars in ({"0", "O"}, {"1", "I"}, {"6", "G"}) for chars in differences):
                row["value"] = None
                row["candidates"] = list(dict.fromkeys([*row["candidates"], original]))
                return "存在易混字符，请对照局部图，未作替换"
    row["matched"] = False
    return "编号不同，请人工核实预期来源和换签情况"


def _read_one(img, top, expected, rule, reader):
    x1, y1, x2, y2 = 15, top - 6, 626, top + 81
    label = img.crop((x1, y1, x2, y2))
    row: dict[str, Any] = dict(
        raw=None,
        barcode=None,
        value=None,
        matched=None,
        candidates=[],
        confidence=0.0,
        source="未读出",
        box=[x1 / 640, y1 / 480, x2 / 640, y2 / 480],
        crop="data:image/jpeg;base64," + base64.b64encode(_jpeg(label)).decode("ascii"),
    )
    # The registration pattern is directional. Upside-down or cropped photos
    # intentionally return unknown instead of guessing which band is the seal.
    guide = img.crop((19, top - 2, 621, top + 75)).convert("L")
    if any(guide.getpixel(p) > 54 for p in ((9, 8), (592, 8), (9, 67))) or guide.getpixel((592, 67)) < 185:
        row["reason"] = "无法确认方向或边界，请按框重拍"
        return row
    band = img.crop((35, top, 603, top + BAR_H))
    strict = _barcode(band)
    # Only accept a single readable symbol consistent across all three scanlines.
    import zxingcpp

    decoded = zxingcpp.read_barcodes(band, try_rotate=False, try_downscale=False, try_invert=False)
    barcode = decoded[0].text if strict and len(decoded) == 1 and decoded[0].text == strict else None
    text_img = img.crop((X0, top + 36, X0 + SLOT * MAX_LEN, top + 36 + CHAR_H))
    raw, confidence = reader(text_img)
    if raw is not None and (not isinstance(raw, str) or len(raw) > 64):
        raise ValueError("invalid recognition text")
    if not isfinite(confidence) or not 0 <= confidence <= 1:
        raise ValueError("invalid recognition confidence")
    row.update(
        barcode=barcode,
        raw=raw,
        confidence=float(confidence),
        candidates=list(dict.fromkeys(x for x in (barcode, raw) if x)),
        source=(
            "条码与印刷文字" if barcode and raw else "条码" if barcode else "印刷文字" if raw else "未读出"
        ),
    )
    row["reason"] = _decision(row, expected, rule)
    return row


def recognize(
    raw: bytes,
    tracking: list[str],
    seal: str | None,
    *,
    carrier: str = "DEMO",
    reader=None,
    model_version: str = MODEL_VERSION,
) -> dict:
    """Decode bytes in memory only. Explicitly abstain on unsupported photos."""
    if not isinstance(raw, bytes) or not raw or len(raw) > 16 * 1024 * 1024:
        raise ValueError("bad image length")
    if reader is not None and (not model_version or model_version == MODEL_VERSION):
        raise ValueError("unversioned recognition model")
    try:
        with Image.open(BytesIO(raw), formats=("JPEG", "PNG")) as original:
            if original.width * original.height > 16_000_000 or getattr(original, "is_animated", False):
                raise ValueError("unsupported image")
            if original.size != (640, 480):
                original.load()
                # Do not resize arbitrary external files into this camera-specific layout.
                rejected: dict[str, Any] = dict(
                    raw=None,
                    barcode=None,
                    candidates=[],
                    value=None,
                    matched=None,
                    confidence=0.0,
                    source="未读出",
                    reason="取景规格不同，请打开原图人工核对",
                    box=[],
                    crop="",
                )
                return dict(
                    model_version=model_version,
                    format_version=FORMAT_VERSION,
                    carrier=carrier,
                    quality="非演练机位，请人工核对",
                    tracking=rejected.copy(),
                    seal=rejected.copy(),
                )
            image = original.convert("RGB")
    except (OSError, Image.DecompressionBombError, SyntaxError) as e:
        raise ValueError("image decode failure") from e
    rows = {
        "tracking": _read_one(image, ROWS["tracking"], tracking, carrier, reader or _printed_line),
        "seal": _read_one(image, ROWS["seal"], [seal] if seal else [], "SEAL", reader or _printed_line),
    }
    adequate = all(r["raw"] and r["barcode"] and r["confidence"] >= 0.85 for r in rows.values())
    return dict(
        model_version=model_version,
        format_version=FORMAT_VERSION,
        carrier=carrier,
        quality="清晰" if adequate else "请检查清晰度、反光和取景边界",
        **rows,
    )


def _classification(actual, truth):
    if actual is None:
        return "unknown"
    if actual:
        return "correct_match" if truth else "false_match"
    return "false_reject" if truth else "correct_reject"


def rates(records):
    """Missing reviews are not confirmations. Input correction denotes operator intervention."""
    count = dict(correct_match=0, false_match=0, correct_reject=0, false_reject=0, unknown=0)
    reviewed = corrected = 0
    for row in records:
        if not isinstance(row["ground_truth"], bool):
            raise ValueError("missing reference label")
        if row["observed"] is not None and not isinstance(row["observed"], bool):
            raise ValueError("invalid match state")
        count[_classification(row["observed"], row["ground_truth"])] += 1
        if row.get("correction") is not None:
            if not isinstance(row["correction"], bool):
                raise ValueError("invalid correction state")
            reviewed += 1
            corrected += int(row["correction"])
    n = sum(count.values())
    return dict(
        total=n,
        **count,
        rates_of_all={k: round(v / n, 6) if n else None for k, v in count.items()},
        human_reviewed=reviewed,
        human_corrections=corrected if reviewed else None,
        human_correction_rate=round(corrected / reviewed, 6) if reviewed else None,
    )


def sample_report():
    """Track matching errors separately from unknown outputs. No operator study is simulated."""
    groups = []
    examples = []
    for carrier in ("DEMO", "FIXED"):
        cases = [
            ("leading", "000086", True),
            ("match", "IN-9016", True),
            ("match", "IN9016", carrier == "DEMO"),
            ("match", "IN-9023", False),
            ("match", "IN-9O16", False),
            ("uncertain", "IN-9016", True),
            ("glare", "IN-9016", True),
            ("blur", "IN-9016", True),
            ("flipped", "IN-9016", True),
        ]
        group = []
        for scene, reference, truth in cases:
            data = demo_photo(scene)
            started = perf_counter()
            result = recognize(data, [reference], "F-28", carrier=carrier)
            elapsed = round((perf_counter() - started) * 1000, 3)
            row = result["tracking"]
            actual = row["matched"]
            key = _classification(actual, truth)
            group.append(
                dict(
                    scenario=scene,
                    image=f"ocr-images/{scene}.jpg",
                    carrier=carrier,
                    reference=reference,
                    ground_truth=truth,
                    observed=actual,
                    category=key,
                    raw=row["raw"],
                    barcode=row["barcode"],
                    confidence=row["confidence"],
                    reason=row["reason"],
                    ms=elapsed,
                )
            )
        examples.extend(group)
        groups.append(dict(carrier=carrier, **rates(group)))
    return dict(
        model_version=MODEL_VERSION,
        format_version=FORMAT_VERSION,
        synthetic=True,
        target="tracking",
        carriers=groups,
        examples=examples,
    )

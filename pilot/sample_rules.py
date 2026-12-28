"""Only normalized, explicitly consented sample regions are eligible for review."""

from base64 import b64decode, b64encode
from hashlib import sha256
import io
from pathlib import Path
import re
from PIL import Image, ImageOps, ImageDraw
from core.common import require, decode, Problem
from pilot import advice_model as model

ROOT = Path(__file__).with_name("challenge_set")
SET_HASH = "49a6eed8080093770bbe03f2f0b0f0e948405f5ab30acac7acb56a6eb75aa670"
STAGES = ("SHIP", "RETURN", "SERVICE")
KINDS = ("DEMO", "REAL")
SPLITS = ("DEV", "TEST")
STATES = ("OPEN", "SECOND", "CONFLICT", "READY", "WITHDRAWN")
FIELDS = ("quality", "product", "count", "mark", "zone", "package")


def check(ok):
    require(ok, 422, "SAMPLE_FIELDS")


def ref(data):
    check(type(data) is dict and set(data) == set(FIELDS))
    for key in FIELDS:
        v = data[key]
        if key == "count":
            check(v is None or type(v) is int and 1 <= v <= 999)
        else:
            check(v in model.OPTIONS[key])
    require(data["quality"] != "UNKNOWN", 422, "SAMPLE_UNCERTAIN")
    if data["quality"] != "CLEAR":
        check(
            all(data[k] == "UNKNOWN" for k in ("product", "package", "mark", "zone"))
            and data["count"] is None
        )
    if data["product"] == "UNKNOWN":
        check(data["count"] is None and data["mark"] == "UNKNOWN")
    if data["mark"] in ("UNKNOWN", "NORMAL"):
        check(data["zone"] == "UNKNOWN")
    else:
        check(data["zone"] != "UNKNOWN")
    return data


def challenges():
    raw = (ROOT / "cases.json").read_bytes()
    require(sha256(raw).hexdigest() == SET_HASH, 409, "SAMPLE_INTEGRITY")
    cases = decode(raw)
    check([c["id"] for c in cases] == [f"H{i:02d}" for i in range(1, 13)])
    result = []
    for c in cases:
        image = (ROOT / (c["id"] + ".jpg")).read_bytes()
        require(sha256(image).hexdigest() == c["sha256"], 409, "SAMPLE_INTEGRITY")
        result.append((dict(c, truth=ref(c["truth"])), image))
    return result


def split(cohort):
    check(type(cohort) is str and re.fullmatch(r"LOT-[A-F0-9]{10}", cohort))
    return "TEST" if int(sha256(cohort.encode()).hexdigest(), 16) % 5 == 0 else "DEV"


def reject_fixture(region):
    """Block unmodified shipped fixtures. Other provenance still requires an authorizing reviewer."""
    check(type(region) is dict and type(region.get("image")) is str)
    try:
        raw = b64decode(region["image"], validate=True)
    except ValueError:
        raise Problem(422, "SAMPLE_IMAGE") from None
    fp = sha256(raw).hexdigest()
    for path in (ROOT, ROOT.with_name("quality_set")):
        for file in path.glob("*.jpg"):
            require(sha256(file.read_bytes()).hexdigest() != fp, 422, "SAMPLE_SYNTHETIC")


def box(area, width, height):
    check(type(area) is list and len(area) == 4 and all(type(v) is int for v in area))
    x, y, w, h = area
    check(0 <= x and 0 <= y and w > 0 and h > 0 and x + w <= 100 and y + h <= 100)
    return (
        width * x // 100,
        height * y // 100,
        (width * (x + w) + 99) // 100,
        (height * (y + h) + 99) // 100,
    )


def sanitize(b):
    check(set(b) == {"image", "crop", "masks"})
    check(type(b["image"]) is str and 0 < len(b["image"]) <= 5600000)
    check(type(b["masks"]) is list and len(b["masks"]) <= 12)
    try:
        raw = b64decode(b["image"], validate=True)
        require(len(raw) <= 4 * 1024 * 1024, 413, "SAMPLE_SIZE")
        with Image.open(io.BytesIO(raw), formats=("JPEG", "PNG")) as source:
            check(source.width * source.height <= 12000000 and not getattr(source, "is_animated", False))
            rgba = ImageOps.exif_transpose(source).convert("RGBA")
            im = Image.new("RGB", rgba.size, "white")
            im.paste(rgba, mask=rgba.getchannel("A"))
            del rgba
            for mask in b["masks"]:
                ImageDraw.Draw(im).rectangle(box(mask, *im.size), fill="black")
            crop = im.crop(box(b["crop"], *im.size))
            check(min(crop.size) >= 80)
            crop.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            crop.info.clear()
            crop.save(out, "JPEG", quality=89)
            data = out.getvalue()
            require(0 < len(data) <= 1024 * 1024, 413, "SAMPLE_SIZE")
            return data
    except (ValueError, OSError, OverflowError, Image.DecompressionBombError, SyntaxError):
        raise Problem(422, "SAMPLE_IMAGE") from None


def preview(photo):
    return dict(image=b64encode(photo).decode(), fingerprint=sha256(photo).hexdigest())


def score(truth, frame):
    result = {}
    for k in FIELDS:
        if truth[k] is None or truth[k] == "UNKNOWN":
            if k in ("count", "product", "mark", "package") and frame[k] not in ("UNKNOWN", None):
                result[k] = False
            continue
        result[k] = truth[k] == frame[k] and (
            k == "quality" or frame["quality"] == "CLEAR" and frame["confidence"] == "HIGH"
        )
    if frame["code"] is not None:
        result["code"] = False
    return result


def classify(truth, frame):
    grades = score(truth, frame)
    abnormal = ("GREEN_PATCH", "BROWN_PATCH", "EXPOSED_FLESH", "FOREIGN")
    positive = truth["mark"] in abnormal
    usable = frame["quality"] == "CLEAR" and frame["confidence"] == "HIGH"
    detected = usable and frame["mark"] in abnormal
    return dict(
        scores=grades,
        passed=all(grades.values()),
        miss=positive and not detected,
        false_alarm=truth["mark"] == "NORMAL" and detected,
        abstained=truth["quality"] == "CLEAR" and not usable,
    )

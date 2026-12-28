"""Pixel-based citrus fixture. Restrict this small detector to the controlled demonstration."""

import json
import random
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import numpy as np
from fastapi import Request
from PIL import Image, ImageDraw

from phase2.vision_features import photo
from phase3.access import scope

MODEL_VERSION = "sim-citrus-localizer-1.1"
CLASSES = ["疑似霉斑", "压伤", "破损", "可见异物", "自然纹理", "无法判读"]
PRE = "rgb-grid3-central-390x270-v1"
TRANSFORM = "xyxy-half-open-oriented-v1"
COLORS = [(74, 101, 63), (142, 46, 15), (255, 229, 142), (37, 89, 179), (123, 76, 32)]
ROOT = Path(__file__).parent / "models"
THRESHOLD = 0.60


APPROVED = {
    "baseline": (
        "sim-citrus-localizer-1.0",
        "2d6bf20f383248f7f050ac62c018317d64e8f63fb0cdba2f1efb550df8d850df",
        "7401652a502560fe390ff7af14b215a94960a829938199235c8cc43ef68267cf",
    ),
    "tuned": (
        "sim-citrus-localizer-1.1",
        "7868327cdd3f0dcad6adc71a3f23bdee926afed909631def8dbeff284a5d81de",
        "bba2e516d39aebbc7fb6318807d1c4e81c36855bff8da2d16f3bce7c09c104d7",
    ),
}


def model_path(model, ext, root=ROOT):
    if model not in ("baseline", "tuned"):
        raise ValueError("unknown weights")
    return root / (model + "." + ext)


def sample(seed):
    if type(seed) is not int or not 0 < seed <= 1000000:
        raise ValueError("seed")
    rng = random.Random(seed)
    image = Image.open(BytesIO(photo(seed))).convert("RGB").resize((1000, 800))
    truth = None
    kind = (seed - 1) % 6
    draw = ImageDraw.Draw(image)
    if kind != 5:
        x, y = rng.randint(412, 580), rng.randint(365, 466)
        w, h = rng.randint(27, 45), rng.randint(22, 38)
        color = tuple(max(0, min(255, n + rng.randint(-10, 10))) for n in COLORS[kind])
        rect = [x - w, y - h, x + w, y + h]
        if kind == 3:
            draw.rounded_rectangle(rect, radius=7, fill=color)
            draw.line((x - w + 5, y - 8, x + w - 5, y + 8), fill=(203, 223, 239), width=4)
        elif kind == 2:
            draw.polygon(
                [
                    (x - w, y),
                    (x - 6, y - h),
                    (x + 1, y - 3),
                    (x + w, y - 10),
                    (x + 5, y + h),
                    (x - 8, y + 4),
                ],
                fill=color,
            )
        else:
            draw.ellipse(rect, fill=color)
            for _ in range(32):
                px, py = x + rng.randint(-w + 7, w - 7), y + rng.randint(-h + 6, h - 6)
                if ((px - x) / w) ** 2 + ((py - y) / h) ** 2 < 0.78:
                    draw.ellipse((px, py, px + 4, py + 4), fill=tuple(min(255, n + 22) for n in color))
        truth = {"bbox": [x - w, y - h, x + w + 1, y + h + 1], "class_id": kind}
    # A different light and a harmless dark reflection on a few held-out examples.
    if seed > 300 and seed % 13 == 0:
        draw.ellipse((422, 373, 485, 427), fill=(129, 66, 34))
    b = BytesIO()
    image.save(b, "JPEG", quality=92)
    return b.getvalue(), truth


@lru_cache(maxsize=36)
def demo_photo(seed: int) -> bytes:
    return sample(seed)[0]


def features(raw):
    try:
        with Image.open(BytesIO(raw)) as im:
            if im.size != (1000, 800) or im.format != "JPEG":
                raise ValueError("camera")
            roi = np.asarray(im.convert("RGB").crop((305, 288, 695, 558)), dtype=np.float32)
    except (ValueError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError("invalid simulated capture") from exc
    r, g, b = roi.transpose(2, 0, 1)
    mask = (r < 170) | ((g > 175) & (b > 95))
    # Keep the central fruit surface; exclude the calibration strip and leaf.
    yy, xx = np.indices(mask.shape)
    mask &= ((xx - 195) / 160) ** 2 + ((yy - 130) / 129) ** 2 < 1
    mask[:33, :] = False
    mask[:64, 190:] = False
    # Remove isolated peel speckles and measure only the largest connected patch.
    filled = mask.reshape(90, 3, 130, 3).sum(axis=(1, 3)) >= 7
    cells = set(zip(*np.nonzero(filled), strict=True))
    best: set[tuple[int, int]] = set()
    while cells:
        stack = [cells.pop()]
        region = set(stack)
        while stack:
            sy, sx = stack.pop()
            for n in ((sy + 1, sx), (sy - 1, sx), (sy, sx + 1), (sy, sx - 1)):
                if n in cells:
                    cells.remove(n)
                    region.add(n)
                    stack.append(n)
        if len(region) > len(best):
            best = region
    keep = np.zeros_like(filled)
    for sy, sx in best:
        keep[sy, sx] = True
    mask &= keep.repeat(3, axis=0).repeat(3, axis=1)
    if mask.sum() < 250:
        return None, None
    y, x = np.nonzero(mask)
    box = [int(x.min() + 305), int(y.min() + 288), int(x.max() + 306), int(y.max() + 289)]
    rgb = roi[mask] / 255
    means = rgb.mean(axis=0)
    a = np.concatenate(
        [means, means * means, rgb.std(axis=0), [mask.sum() / ((box[2] - box[0]) * (box[3] - box[1])), 1.0]]
    )
    return box, a.astype(np.float32)


def weight_hash(weights):
    return sha256(np.asarray(weights, dtype="<f4").tobytes()).hexdigest()


def compatible(model):
    try:
        return bool(
            model["classes"] == CLASSES
            and model["preprocess"] == PRE
            and model["transform"] == TRANSFORM
            and model["weights_hash"] == weight_hash(model["weights"])
            and np.asarray(model["weights"]).shape == (11, 5)
            and (model["model_version"], model["weights_hash"], model["onnx_hash"]) in APPROVED.values()
            and model["threshold"] == THRESHOLD
            and model["allowed"] == ["SIM-CITRUS", "RC-02"]
        )
    except (TypeError, KeyError, ValueError, OverflowError):
        return False


def load_model(name, root=ROOT):
    data = json.loads(model_path(name, "json", root).read_text("utf8"))
    if (
        not compatible(data)
        or data["model_version"] != APPROVED[name][0]
        or sha256(model_path(name, "onnx", root).read_bytes()).hexdigest() != data["onnx_hash"]
    ):
        raise ValueError("model package mismatch")
    return data


def output(box, scores):
    k = int(np.argmax(scores))
    if float(scores[k]) < THRESHOLD:
        return []
    return [dict(bbox=box, class_id=k, confidence=round(float(scores[k]), 6))]


def scores(a, model):
    v = a @ np.asarray(model["weights"], dtype=np.float32)
    y = np.exp(v - v.max())
    return y / y.sum()


def infer(raw, model):
    if not compatible(model):
        return []
    box, a = features(raw)
    return [] if a is None else output(box, scores(a, model))


def predict(raw: bytes) -> list[dict]:
    return infer(raw, load_model("tuned"))


def iou(a, b):
    def area(r):
        return (r[2] - r[0]) * (r[3] - r[1])

    overlap = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
    return overlap / (area(a) + area(b) - overlap)


def install(env):
    @env.app.get("/v3/quality")
    def report(request: Request):
        with scope(env, request, ("SUPERVISOR",)):
            return json.loads((ROOT / "metrics.json").read_text("utf8"))

"""Upright source coordinates and leakage-resistant annotated image partitions."""

from collections import defaultdict
from itertools import product
from math import isfinite

from core.common import Problem, digest, require

CLASSES = ["疑似霉斑", "压伤", "破损", "可见异物", "自然纹理", "无法判读"]
GUIDE = "SIM-CITRUS-G1"
SPLIT = {"validation_day": 8, "test_day": 11, "unseen_station": "NEW"}


def checked(coords, w, h):
    require(
        isinstance(coords, (tuple, list))
        and len(coords) == 4
        and all(type(n) in (int, float) and -(10**8) <= n <= 10**8 and isfinite(n) for n in coords),
        422,
        "INVALID_BOX",
    )
    x1, y1, x2, y2 = coords
    require(0 <= x1 < x2 <= w, 422, "BOX_LEFT_OR_RIGHT")
    require(0 <= y1 < y2 <= h, 422, "BOX_TOP_OR_BOTTOM")
    return list(coords)


def annotation(raw, w, h):
    require(isinstance(raw, dict) and set(raw) == {"class_id", "bbox"}, 422, "LABEL_FIELDS")
    cls = raw["class_id"]
    require(type(cls) is int and 0 <= cls < len(CLASSES), 422, "LABEL_CLASS")
    return dict(class_id=cls, bbox=checked(raw["bbox"], w, h))


def to_yolo(box, w, h):
    x, y, r, b = annotation(box, w, h)["bbox"]
    vals = ((x + r) / (2 * w), (y + b) / (2 * h), (r - x) / w, (b - y) / h)
    require(min(vals[2:]) >= 1e-9, 422, "BOX_PRECISION")
    return str(box["class_id"]) + " " + " ".join(f"{k:.12f}" for k in vals)


def from_yolo(line, w, h):
    require(isinstance(line, str) and len(line) < 300, 422, "YOLO_LINE")
    try:
        cls, cx, cy, dx, dy = line.split()
        x, y, r, b = map(float, (cx, cy, dx, dy))
        i = int(cls)
    except ValueError as exc:
        raise Problem(422, "YOLO_LINE") from exc
    require(all(0 < n <= 1 for n in (x, y, r, b)), 422, "YOLO_RANGE")
    # Only recover sub-nanopixel export rounding at an outer edge.
    box = [
        round((x - r / 2) * w, 8),
        round((y - b / 2) * h, 8),
        round((x + r / 2) * w, 8),
        round((y + b / 2) * h, 8),
    ]
    return annotation(dict(class_id=i, bbox=box), w, h)


class Transform:
    """Order: clockwise preview rotation, crop, rounded resize, integer letterbox."""

    def __init__(self, w, h, rotation=0, crop=None, target_w=640, target_h=640):
        require(
            all(type(v) is int and 0 < v <= 50000 for v in (w, h, target_w, target_h)), 422, "DIMENSIONS"
        )
        require(type(rotation) is int and rotation in (0, 90, 180, 270), 422, "ROTATION")
        self.w, self.h, self.rotation = w, h, rotation
        rw, rh = (h, w) if rotation in (90, 270) else (w, h)
        x, y, r, b = checked(crop if crop is not None else [0, 0, rw, rh], rw, rh)
        require(all(type(v) is int for v in (x, y, r, b)), 422, "CROP_PIXELS")
        scale = min(target_w / (r - x), target_h / (b - y))
        nw, nh = round((r - x) * scale), round((b - y) * scale)
        require(nw > 0 and nh > 0, 422, "TINY_CROP")
        self.ox, self.oy = x, y
        self.sx, self.sy = nw / (r - x), nh / (b - y)
        self.left, self.top = (target_w - nw) // 2, (target_h - nh) // 2
        self.right, self.bottom = self.left + nw, self.top + nh
        self.spec = dict(
            source=[w, h],
            rotation=rotation,
            crop=[x, y, r, b],
            resized=[nw, nh],
            padding=[self.left, self.top, target_w - self.right, target_h - self.bottom],
            scale=[self.sx, self.sy],
            version="SIM-BOX-1",
        )
        self.key = digest(self.spec)

    def _turn(self, x, y, back):
        w, h = self.w, self.h
        if back:
            return {0: (x, y), 90: (y, h - x), 180: (w - x, h - y), 270: (w - y, x)}[self.rotation]
        return {0: (x, y), 90: (h - y, x), 180: (w - x, h - y), 270: (y, w - x)}[self.rotation]

    def _map(self, coords, back):
        if not back:
            checked(coords, self.w, self.h)
        else:
            x, y, _, _ = checked(coords, self.right, self.bottom)
            require(x >= self.left and y >= self.top, 422, "IN_PADDING")
        corners = []
        for x, y in product(coords[::2], coords[1::2]):
            if back:
                px = (x - self.left) / self.sx + self.ox
                py = (y - self.top) / self.sy + self.oy
                corners.append(self._turn(px, py, True))
            else:
                px, py = self._turn(x, y, False)
                corners.append(((px - self.ox) * self.sx + self.left, (py - self.oy) * self.sy + self.top))
        xs, ys = zip(*corners, strict=True)
        result = [round(v, 8) for v in (min(xs), min(ys), max(xs), max(ys))]
        if back:
            return checked(result, self.w, self.h)
        require(result[0] >= self.left and result[1] >= self.top, 422, "OUTSIDE_CROP")
        return checked(result, self.right, self.bottom)

    def original(self, bbox):
        return self._map(bbox, True)

    def preview(self, bbox):
        return self._map(bbox, False)


def partition(rows):
    """Connect related units even through an excluded intermediary, then isolate late/station cohorts."""
    ids = {r["asset_id"]: r for r in rows}
    require(len(ids) == len(rows), 422, "DUPLICATE_ASSET")
    parent = {key: key for key in ids}
    links: dict[tuple, str] = {}

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i, row in sorted(ids.items()):
        for key in ("order", "physical", "video", "batch", "source_hash", "near"):
            v = row.get(key)
            if v:
                foreign = links.setdefault((key, v), i)
                parent[root(i)] = root(foreign)
    groups: dict[str, list] = defaultdict(list)
    for i in sorted(ids):
        groups[root(i)].append(i)
    result: dict = dict(train=[], valid=[], test=[], excluded={}, groups=[], policy=SPLIT)
    for group in sorted(groups.values()):
        eligible = []
        for i in group:
            row = ids[i]
            if not row["authorized"]:
                result["excluded"][i] = "NO_RIGHT"
            elif not row["approved"]:
                result["excluded"][i] = "UNCONFIRMED"
            else:
                eligible.append(i)

        def section(i):
            row = ids[i]
            if row["station"] == SPLIT["unseen_station"] or row["day"] >= SPLIT["test_day"]:
                return 2
            return 1 if row["day"] >= SPLIT["validation_day"] else 0

        # Never move a previously held-out cohort back to train after withdrawal.
        floor = max(map(section, group))
        split = ("train", "valid", "test")[floor]
        result["groups"].append({"ids": group, "split": split})
        for i in eligible:
            if section(i) != floor:
                result["excluded"][i] = "CONFLICT"
            else:
                result[split].append(i)
    for name in ("train", "valid", "test"):
        result[name].sort()
    return result

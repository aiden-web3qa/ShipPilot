"""Deterministic fixtures. Visibility checks are geometry on a synthetic scene only."""

import json
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def config():
    return json.loads((ROOT / "config/sites/demo.json").read_text("utf8"))


def evaluate(purpose, items):
    used = set()
    retakes = []
    for row in items:
        if row["origin"] == "RETAKE":
            if not row.get("actor") or not row.get("at"):
                raise ValueError("retake requires operator and time")
            retakes.append(row)
        elif row["origin"] == "ORIGINAL" and row.get("readable", True):
            used.add(row["role"])
        else:
            continue
    missing = sorted(set(config()["materials"][purpose]) - used)
    return {"missing": missing, "retakes": retakes, "can_submit": False}


def walkthrough(*, blocked=False, neighbor=False):
    # Projected maximum carton. Require both seal corners inside the side camera's crop.
    crop = (20, 12, 620, 350)
    other_label = (600, 100, 650, 130) if neighbor else (650, 100, 740, 130)
    seal = (190, 216, 390, 256)
    shade = (255, 200, 330, 265) if blocked else (10, 4, 50, 34)

    def overlap(a, b):
        return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])

    out = []
    for light, lux in [("morning", 410), ("evening", 235)]:
        for kind, station, marks in [
            ("ice", "ST-03", [0, 1200, 9400, 36900, 42500]),
            ("plain", "ST-03", [0, 1000, 7600, 29200, 38700]),
            ("reboxed", "RC-02", [0, 3100, 5100, 13500, 53300, 66500]),
        ]:
            stage = config()["stations"][station]["purpose"]
            visible = (
                seal[0] >= crop[0] and seal[1] >= crop[1] and seal[2] <= crop[2] and seal[3] <= crop[3]
            )
            timeline = dict(zip(config()["stages"][stage], marks, strict=True))
            next_scan = marks[-1] + {"ice": 2200, "plain": 1800, "reboxed": 3400}[kind]
            out.append(
                dict(
                    station=station,
                    kind=kind,
                    lighting=light,
                    simulated=True,
                    readable=visible and not overlap(shade, seal) and lux >= 200,
                    foreign_label=overlap(crop, other_label),
                    elapsed_ms=marks[-1],
                    timeline=timeline,
                    next_scan_ms=next_scan,
                    scan_interval_ms=next_scan - timeline["SCAN"],
                )
            )
    return out


@dataclass
class ReplayScanner:
    chunks: list[bytes]

    def __iter__(self):
        buff = b""
        for chunk in self.chunks:
            buff += chunk
            while b"\r\n" in buff:
                scan, buff = buff.split(b"\r\n", 1)
                if scan:
                    yield scan.decode("utf8")


@dataclass
class ReplayScale:
    step: int = 2

    def __iter__(self):
        rows = json.loads(next((ROOT / "tests/fixtures").glob("02-*.json")).read_text("utf8"))["exchanges"]
        yield from rows[self.step - 1]["body"]["manifest"]["weight"]["weighing_trace_json"]


@dataclass
class FileCamera:
    paths: list[Path]

    def __iter__(self):
        for path in self.paths:
            yield path.read_bytes()

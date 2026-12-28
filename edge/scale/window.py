import json
from collections import deque
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from statistics import median

CFG = json.loads(
    next((Path(__file__).resolve().parents[2] / "tests/fixtures").glob("03-*.json")).read_text("utf8")
)["lock_demo"]


def stable_weight(rows):
    if len(rows) != CFG["samples"] or rows[-1][0] - rows[0][0] < CFG["min_span_ms"]:
        return None
    if any(not 0 < b[0] - a[0] <= CFG["max_gap_ms"] for a, b in zip(rows, rows[1:], strict=False)):
        return None
    vals = [r[1] for r in rows]
    center = Decimal(str(median(vals)))
    if (
        center < CFG["min_load_g"] * 1000
        or max(abs(x - center) for x in vals) > CFG["max_abs_deviation_g"] * 1000
    ):
        return None
    if abs(median(vals[:3]) - median(vals[-3:])) > CFG["max_median_drift_g"] * 1000:
        return None
    d = CFG["scale_resolution_g"] * 1000
    return int((center / d).quantize(Decimal(1), rounding=ROUND_HALF_UP)) * d


class Window:
    def __init__(self, allow_software=False):
        self.epoch = 0
        self.allow = allow_software
        self.reset()

    def reset(self, zero=False):
        self.epoch += 1
        self.zero = zero
        self.seen = set()
        self.last = None
        self.window: deque[tuple[int, int]] = deque(maxlen=CFG["samples"])
        self.bad = 0
        self.lock = None

    def push(self, r, t):
        if r.error:
            self.reset()
            return r.error
        if r.seq is not None and r.seq in self.seen:
            return "DUPLICATE"
        if self.last is not None and not 0 < t - self.last <= CFG["max_gap_ms"]:
            self.reset(self.zero)
        if r.seq is not None:
            self.seen.add(r.seq)
        self.last = t
        if self.lock is not None:
            self.bad = self.bad + 1 if abs(r.mg - self.lock) > CFG["revoke_over_g"] * 1000 else 0
            if self.bad >= CFG["revoke_count"]:
                self.reset(self.zero)
                return "REVOKE"
            return "SAMPLE"
        if r.stable is False or (r.stable is None and not self.allow):
            self.window.clear()
            return "UNSTABLE"
        if r.mg == 0:
            self.zero = True
            self.window.clear()
            return "ZERO"
        if not self.zero:
            return "NEED_ZERO"
        self.window.append((t, r.mg))
        self.lock = stable_weight(list(self.window))
        return "LOCK" if self.lock else "SAMPLE"

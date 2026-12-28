"""Independent evidence for an outage drill. No network state inferred from disk samples."""

import csv
from collections import deque
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

WATCH = (
    "sample_utc",
    "elapsed_s",
    "free_bytes",
    "sealed",
    "backlog",
    "oldest_pending_utc",
    "pending_bytes",
    "verified_bytes",
)
DAY = 86400
SHIFT = DAY // 3


def _stamp(s):
    t = datetime.fromisoformat(s)
    offset = t.utcoffset()
    if offset is None or offset.total_seconds() != 0:
        raise ValueError("UTC_REQUIRED")
    return t


def _natural(s):
    if not s.isascii() or not s.isdecimal() or len(s) > 19:
        raise ValueError("BAD_COUNTER")
    return int(s)


def analyze_sample(path: Path) -> dict:
    """Validate only the local ops.watch output. Never treat a camera clock as the elapsed clock."""
    path = Path(path)
    if not path.is_file() or path.stat().st_size > 16 * 1024**2:
        raise ValueError("SAMPLE_SIZE")
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f, strict=True)
        if tuple(next(reader, ())) != WATCH:
            raise ValueError("SAMPLE_SCHEMA")
        least = None
        previous = None
        last = gap = first = Decimal(0)
        n = peak = 0
        bad_clock = 0
        counters_reset = False
        first_sealed = first_signed = first_backlog = 0
        first_total = 0
        sealed = backlog = signed = pending = 0
        for n, fields in enumerate(reader, 1):
            if n > 50000 or len(fields) != len(WATCH) or any(len(k) > 80 for k in fields):
                raise ValueError("SAMPLE_ROW")
            stamp = _stamp(fields[0])
            try:
                elapsed = Decimal(fields[1])
            except InvalidOperation as exc:
                raise ValueError("ELAPSED") from exc
            if (
                not elapsed.is_finite()
                or not 0 <= elapsed <= 31 * DAY
                or elapsed.as_tuple().exponent not in (0, -1, -2, -3)
            ):
                raise ValueError("ELAPSED")
            if previous is not None:
                if elapsed <= last:
                    raise ValueError("NONMONOTONIC")
                if abs((stamp - previous).total_seconds() - float(elapsed - last)) > 2:
                    bad_clock += 1
            previous = stamp
            free, total, waiting, p, v = (_natural(fields[i]) for i in (2, 3, 4, 6, 7))
            if (
                waiting > total
                or bool(waiting) != bool(fields[5])
                or (not waiting and p)
                or (total == waiting and v)
            ):
                raise ValueError("INCONSISTENT_SAMPLE")
            if fields[5]:
                _stamp(fields[5])
            if n == 1:
                first = elapsed
                first_sealed = total
                first_signed = v
                first_backlog = waiting
                first_total = p + v
            elif total < sealed or v < signed or p + v < pending + signed:
                counters_reset = True
            sealed, backlog, pending, signed = total, waiting, p, v
            least = free if least is None else min(least, free)
            gap = max(gap, elapsed - last)
            last = elapsed
            peak = max(peak, waiting)
        if not n:
            raise ValueError("EMPTY_SAMPLE")
    span = float(last - first)
    usable = bool(span and not counters_reset and gap <= 90)
    added = pending + signed - first_total
    synced = signed - first_signed
    return dict(
        source="ops.watch",
        samples=n,
        elapsed_s=float(last),
        span_s=span,
        max_gap_s=float(gap),
        continuous_24h=n > 1 and span >= DAY and gap <= 90,
        network_verified=False,
        field_approved=False,
        wall_clock_jumps=bad_clock,
        counters_reset=counters_reset,
        min_free_bytes=least,
        peak_backlog=peak,
        initial_backlog=first_backlog,
        final_backlog=backlog,
        final_pending_bytes=pending,
        sealed_delta=sealed - first_sealed if usable else None,
        average_ingress_bytes_s=round(added / span, 3) if usable else None,
        average_verified_bytes_s=round(synced / span, 3) if usable else None,
        average_drain_bytes_s=round((synced - added) / span, 3) if usable else None,
    )


def staffing(arrivals_per_hour: int, review_per_hour: int) -> dict:
    """AI unavailable. Every arrival needs a human slot, with a one-hour simulated SLA."""
    waiting: deque[int] = deque()
    shifts = []
    # Accumulate fractional completions per arrival interval. No floating-point drift.
    credit = 0
    for shift in range(3):
        carried = len(waiting)
        done = 0
        max_age = 0
        for hour in range(8):
            for i in range(arrivals_per_hour):
                at = SHIFT * shift + hour * 3600 + (i * 3600) // arrivals_per_hour
                end = SHIFT * shift + hour * 3600 + ((i + 1) * 3600) // arrivals_per_hour
                waiting.append(at)
                credit += review_per_hour
                while credit >= arrivals_per_hour and waiting:
                    # Do not transfer unused service time from an idle worker to a future case.
                    finished = end - ((credit - arrivals_per_hour) * 3600) // (
                        review_per_hour * arrivals_per_hour
                    )
                    credit -= arrivals_per_hour
                    done += 1
                    max_age = max(max_age, finished - waiting.popleft())
                if not waiting:
                    credit = 0
        cutoff = SHIFT * (shift + 1)
        oldest = 0 if not waiting else cutoff - waiting[0]
        shifts.append(
            dict(
                shift=shift + 1,
                carried=carried,
                arrivals=arrivals_per_hour * 8,
                completed=done,
                pending=len(waiting),
                oldest_s=oldest,
                max_age_s=max(oldest, max_age),
                due_15m=sum(2700 <= cutoff - t < 3600 for t in waiting),
                overdue=sum(cutoff - t >= 3600 for t in waiting),
            )
        )
    return dict(
        shifts=shifts,
        deadline_minutes=60,
        per_hour=review_per_hour,
        deficit_per_hour=max(0, arrivals_per_hour - review_per_hour),
        pending=len(waiting),
        ok=review_per_hour >= arrivals_per_hour
        and not waiting
        and all(s["max_age_s"] <= 3600 for s in shifts),
    )

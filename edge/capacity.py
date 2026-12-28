import shutil
from pathlib import Path

from edge.db import connect


def budget(total, free, longest, margin, backlog=0, rate=0):
    if not total > 0 or not 0 <= free <= total or min(longest, margin, backlog, rate) < 0:
        raise ValueError("capacity")
    used = 100 * (total - free) / total
    available = free - longest - margin
    action = (
        "STOP"
        if available <= 0 or used >= 95
        else "REQUEST_RELEASE"
        if used >= 85
        else "CLEAR_PREVIEW"
        if used >= 70
        else "NORMAL"
    )
    return dict(
        action=action,
        total=total,
        free=free,
        used_percent=round(used, 2),
        reserve=margin,
        longest=longest,
        backlog_bytes=backlog,
        write_bps=rate,
        seconds_left=max(0, available) // rate if rate else None,
    )


def measure(path, simulated=None):
    disk = shutil.disk_usage(path.parent)
    with connect(path) as c:
        pending = c.execute(
            """select coalesce(sum(a.file_size),0) from local_asset a join transfer t using(tenant,evidence_id) where t.state!='VERIFIED' or frozen=1"""
        ).fetchone()[0]
        peak = (
            c.execute(
                "select max(n) from (select sum(file_size) n from local_asset group by evidence_id)"
            ).fetchone()[0]
            or 0
        )
        rate = c.execute("select coalesce(max(write_bps),0) from capture_rate").fetchone()[0]
    result = budget(disk.total, disk.free, max(90_000_000, peak), 67108864, pending, rate)
    if simulated is not None and result["action"] != "STOP":
        result = budget(
            10**10, (100 - simulated) * 10**8, result["longest"], result["reserve"], pending, rate
        )
    if result["used_percent"] >= 70:
        for p in (Path(path).parent / "previews").glob("*.preview.jpg"):
            if not p.is_symlink():
                p.unlink(missing_ok=True)
    return result

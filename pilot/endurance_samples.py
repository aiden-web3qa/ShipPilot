"""H03 offline comparison of two ops.watch logs with a separate DOWN/UP trace.

A successful comparison indicates consistency of aggregates only. Matching
station labels cannot prove that the trace is independent,
the network was down, or every receipt belongs to the corresponding order.
"""

import argparse
import csv
import io
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from core.common import utc
from ops.watch import STATION_FIELDS
from pilot.backlog import DAY, SHIFT, WATCH

SCENARIOS = (
    "NORMAL",
    "MISSING_LINK",
    "SAMPLE_GAP",
    "COUNTER_RESET",
    "NO_DRAIN",
    "LINK_FLAP",
    "CLOCK_JUMP",
    "BYTE_MISMATCH",
)
SIZES = {"ST-03": 45_000_000, "RC-02": 60_000_000}
LINK = ("sample_utc", "elapsed_s", "station", "status", "source")
MAX_SIZE = 16 * 1024**2
MAX_GAP = 90_000
WINDOW = 30 * 60 * 1000
BASE = datetime(2026, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class Point:
    stamp: datetime
    ms: int
    values: tuple[str, ...]


@dataclass(frozen=True)
class Queue:
    # Free space may change between sampler runs even with identical queues.
    free: int = field(compare=False)
    sealed: int
    waiting: int
    oldest: datetime | None
    pending: int
    verified: int

    @property
    def total(self):
        return self.pending + self.verified

    @property
    def done(self):
        return self.sealed - self.waiting


def _date(value: str) -> datetime:
    if not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)", value
    ):
        raise ValueError("UTC_REQUIRED")
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("UTC_REQUIRED") from exc


def _parse(raw: bytes, schema: tuple[str, ...]) -> list[Point]:
    if len(raw) > MAX_SIZE:
        raise ValueError("SAMPLE_SIZE")
    data: list[Point] = []
    try:
        # One record per physical line. Limit before csv parsing a hostile row.
        lines = io.StringIO(raw.decode("utf-8-sig"), newline="")
        header = lines.readline(256).rstrip("\r\n")
        if schema == WATCH and header == ",".join(STATION_FIELDS):
            schema = STATION_FIELDS
        if header != ",".join(schema):
            raise ValueError("SAMPLE_SCHEMA")
        while line := lines.readline(1025):
            if len(line) > 1024 or len(data) >= 50_000:
                raise ValueError("SAMPLE_ROW")
            row = next(csv.reader([line], strict=True))
            if len(row) != len(schema) or any(len(s) > 80 for s in row):
                raise ValueError("SAMPLE_ROW")
            if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,3})?", row[1]):
                raise ValueError("ELAPSED")
            seconds, _, fraction = row[1].partition(".")
            ms = int(seconds) * 1000 + int(fraction.ljust(3, "0"))
            if ms > 31 * DAY * 1000:
                raise ValueError("ELAPSED")
            data.append(Point(_date(row[0]), ms, tuple(row[2:])))
    except (UnicodeError, csv.Error) as exc:
        raise ValueError("SAMPLE_ROW") from exc
    if not data:
        raise ValueError("EMPTY_SAMPLE")
    return data


def _queue(p: Point) -> Queue:
    free, sealed, waiting, oldest, pending, verified = p.values[:6]
    counters = (free, sealed, waiting, pending, verified)
    if any(not re.fullmatch("[0-9]{1,19}", v) for v in counters):
        raise ValueError("BAD_COUNTER")
    return Queue(
        int(free), int(sealed), int(waiting), _date(oldest) if oldest else None, int(pending), int(verified)
    )


def _wall(a: Point, b: Point) -> int:
    return round((b.stamp - a.stamp).total_seconds() * 1000)


def _timing(rows: list[Point]) -> tuple[int, int]:
    """Check both per-step jumps and cumulative drift against the elapsed clock."""
    jumps = int(rows[0].ms != 0)
    gap = 0
    for a, b in zip(rows, rows[1:], strict=False):
        delta = b.ms - a.ms
        wall = _wall(a, b)
        gap = max(gap, delta, wall)
        jumps += int(
            delta <= 0 or wall <= 0 or abs(wall - delta) > 2000 or abs(_wall(rows[0], b) - b.ms) > 2000
        )
    return gap, jumps


def _balanced(count: int, amount: int) -> bool:
    # Nonempty assets only. The aggregate cannot prove individual sizes.
    return count == amount == 0 or 0 < count <= amount


def _check_accounts(points: list[Point], queues: list[Queue]) -> tuple[bool, bool]:
    reset = False
    valid = True
    prev: Queue | None = None
    for i, (row, q) in enumerate(zip(points, queues, strict=True)):
        if (
            bool(q.waiting) != bool(q.oldest)
            or (q.oldest and q.oldest > row.stamp)
            or not _balanced(q.waiting, q.pending)
            or not _balanced(q.done, q.verified)
        ):
            valid = False
        if prev:
            # An empty queue cannot reintroduce work sealed before the last
            # snapshot. Allow the same two-second skew as the clock check.
            if not prev.waiting and q.oldest and points[i - 1].stamp - q.oldest > timedelta(seconds=2):
                valid = False
            added = q.total - prev.total
            signed = q.verified - prev.verified
            opened = q.sealed - prev.sealed
            done = q.done - prev.done
            if min(added, signed, opened, done) < 0:
                reset = True
            if not _balanced(opened, added) or not _balanced(done, signed):
                valid = False
            if (
                prev.oldest
                and q.oldest
                and (prev.oldest > q.oldest or (not done and prev.oldest != q.oldest))
            ):
                valid = False
        prev = q
    return reset, valid


def _link_ok(station: str, link: list[Point], off: list[Point], rec: list[Point]) -> bool:
    """The first UP is the transition marker between independent watch runs."""
    if not link:
        return False
    source = link[0].values[2]
    if source not in ("SIMULATED", "EXTERNAL_UNVERIFIED"):
        return False
    up: Point | None = None
    for row in link:
        site, status, label = row.values
        if site != station or label != source or status not in ("DOWN", "UP"):
            return False
        if status == "UP" and up is None:
            up = row
        if up and status == "DOWN":
            return False
    return bool(
        up
        and up.ms - link[0].ms >= DAY * 1000
        and link[0].stamp <= off[0].stamp
        and off[-1].stamp <= up.stamp <= rec[0].stamp
        and link[-1].stamp >= rec[-1].stamp
    )


def _windows(points: list[Point], queues: list[Queue]) -> dict:
    """Only count intervals with a backlog, ending at the first observed zero."""
    windows = []
    start = 0
    clear = None
    for i, q in enumerate(queues):
        if not q.pending and not q.waiting:
            clear = points[i].ms / 1000
        if i and (clear is not None or i == len(points) - 1 or points[i].ms - points[start].ms >= WINDOW):
            base = queues[start]
            added = q.total - base.total
            signed = q.verified - base.verified
            windows.append(
                dict(
                    end_s=points[i].ms / 1000,
                    added_bytes=added,
                    verified_bytes=signed,
                    net_bytes=signed - added,
                    pending_bytes=q.pending,
                )
            )
            start = i
        if clear is not None:
            break
    return dict(
        first_empty_s=clear,
        added_while_draining_bytes=sum(w["added_bytes"] for w in windows),
        positive_windows=sum(w["net_bytes"] > 0 for w in windows),
        window_count=len(windows),
        windows=windows[-24:],
    )


def _analyze(station: str, scenario: str, files: dict[str, bytes]) -> dict:
    if station not in SIZES:
        raise ValueError("STATION")
    off = _parse(files["offline"], WATCH)
    rec = _parse(files["recovery"], WATCH)
    link = _parse(files["link"], LINK) if "link" in files else []
    scoped = all(len(p.values) == 7 for p in (off[0], rec[0]))
    matched = scoped and all(row.values[-1] == station for rows in (off, rec) for row in rows)
    queues = [_queue(row) for row in off + rec]
    before, after = queues[: len(off)], queues[len(off) :]
    initial, peak, first, last = before[0], before[-1], after[0], after[-1]
    off_gap, off_jumps = _timing(off)
    rec_gap, rec_jumps = _timing(rec)
    link_gap, link_jumps = _timing(link) if link else (0, 0)
    boundary = _wall(off[-1], rec[0])
    offline_ms = off[-1].ms - off[0].ms
    gap = max(off_gap, rec_gap, boundary)
    continuous = offline_ms >= DAY * 1000 and off_gap <= MAX_GAP and not off_jumps
    covered = bool(link_gap <= MAX_GAP and not link_jumps and _link_ok(station, link, off, rec))
    reset, conserved = _check_accounts(off + rec, queues)
    added = last.total - first.total
    signed = last.verified - first.verified
    shifts = [0, 0, 0]
    for i, p in enumerate(off[1:], 1):
        if 0 < p.ms <= DAY * 1000:
            shifts[(p.ms - 1) // (SHIFT * 1000)] += before[i].sealed - before[i - 1].sealed
    windows = _windows(rec, after)
    simulated = scenario != "IMPORT" or any(row.values[2] == "SIMULATED" for row in link)
    metrics = dict(
        source="SIMULATED" if simulated else "UNVERIFIED_IMPORT",
        station_matched=matched,
        samples=len(off) + len(rec),
        link_samples=len(link),
        offline_s=offline_ms / 1000,
        recovery_s=(rec[-1].ms - rec[0].ms) / 1000,
        max_gap_ms=gap,
        link_gap_ms=link_gap,
        continuous_24h=continuous,
        link_covered=covered,
        network_verified=False,
        counters_reset=reset,
        conserved=conserved,
        clock_jumps=off_jumps + rec_jumps + link_jumps,
        min_free_bytes=min(q.free for q in queues),
        peak_backlog=max(q.waiting for q in queues),
        offline_pending_bytes=peak.pending,
        recovery_added_bytes=added,
        recovery_verified_bytes=signed,
        net_drain_bytes=signed - added,
        final_pending_bytes=last.pending,
        final_backlog=last.waiting,
        shift_additions=shifts,
        sha256={name: sha256(raw).hexdigest() for name, raw in files.items()},
        **windows,
    )
    issues = []
    if not scoped:
        issues.append("旧版队列记录缺少工位列，无法核实两段记录的工位归属")
    elif not matched:
        issues.append("队列记录中存在空白或不匹配的工位")
    if not continuous:
        issues.append("断网段未覆盖连续 24 小时")
    if gap > MAX_GAP:
        issues.append("队列采样间隔超过 90 秒")
    if metrics["clock_jumps"] or boundary < 0:
        issues.append("采样起点、顺序或时钟偏差异常")
    if not link:
        issues.append("缺少独立网络状态记录")
    elif not covered:
        issues.append("网络记录的工位、来源、时间覆盖或断网复网顺序不符")
    if not metrics["min_free_bytes"]:
        issues.append("采样期间磁盘可用空间为零")
    if reset:
        issues.append("封存或验签累计计数回退")
    if not conserved:
        issues.append("待传、验签字节与单量或最老任务时间不一致")
    if peak != first:
        issues.append("复网首份队列快照与断网末份不一致")
    if min(shifts) <= 0 or peak.pending <= initial.pending or not peak.waiting:
        issues.append("断网段三班新增封存或积压证据不足")
    if peak.verified != initial.verified or peak.done != initial.done:
        issues.append("断网段出现新增验签记录")
    if windows["added_while_draining_bytes"] <= 0 or last.sealed <= first.sealed:
        issues.append("补传积压期间未观察到新增封存")
    if signed <= added or windows["positive_windows"] != windows["window_count"]:
        issues.append("复网后积压未持续减少")
    if last.pending or last.waiting or windows["first_empty_s"] is None:
        issues.append("复网后未完成清空")
    return dict(
        station=station,
        scenario=scenario,
        simulated=True if simulated else None,
        field_signed=False,
        production_open=False,
        passed=not issues,
        issues=issues,
        summary=("模拟记录" if simulated else "来源未核实的导入记录")
        + ("存在异常" if issues else "汇总数据核对一致")
        + "。不能证明真实断网、逐单一致或现场达标。",
        metrics=metrics,
    )


def _csv(rows: list) -> bytes:
    buf = io.StringIO(newline="")
    csv.writer(buf).writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


def _example(station: str, scenario: str) -> dict[str, bytes]:
    if station not in SIZES or scenario not in SCENARIOS:
        raise ValueError("INVALID_TRIAL")
    size = SIZES[station]
    offline: list = [STATION_FIELDS]
    recovery: list = [STATION_FIELDS]
    link: list = [LINK]
    for minute in range(1801):
        stamp = utc(BASE + timedelta(minutes=minute))
        status = "UP" if minute >= 1440 or (scenario == "LINK_FLAP" and minute == 600) else "DOWN"
        link.append([stamp, minute * 60, station, status, "SIMULATED"])
        if minute <= 1440 and not (scenario == "SAMPLE_GAP" and minute == 180):
            sealed = 1 if scenario == "COUNTER_RESET" and minute == 720 else minute
            clock = (
                utc(BASE + timedelta(minutes=minute, seconds=10))
                if scenario == "CLOCK_JUMP" and minute == 300
                else stamp
            )
            offline.append(
                [
                    clock,
                    minute * 60,
                    160_000_000_000 - minute * size,
                    sealed,
                    sealed,
                    utc(BASE + timedelta(minutes=1)) if sealed else "",
                    sealed * size,
                    0,
                    station,
                ]
            )
        if minute >= 1440:
            elapsed = minute - 1440
            done = elapsed * (1 if scenario == "NO_DRAIN" else 5)
            waiting = minute - done
            oldest = utc(BASE + timedelta(minutes=done + 1)) if waiting else ""
            mismatch = int(scenario == "BYTE_MISMATCH" and minute == 1800)
            recovery.append(
                [
                    stamp,
                    elapsed * 60,
                    160_000_000_000 - minute * size,
                    minute,
                    waiting,
                    oldest,
                    waiting * size + mismatch,
                    done * size,
                    station,
                ]
            )
    files = {"offline": _csv(offline), "recovery": _csv(recovery)}
    if scenario != "MISSING_LINK":
        files["link"] = _csv(link)
    return files


def run(station: str, scenario: str) -> dict:
    return _analyze(station, scenario, _example(station, scenario))


def _local(path: Path) -> Path:
    if str(path).startswith(("//", "\\\\")) or ":" in str(path)[len(path.drive) :]:
        raise ValueError("LOCAL_PATH_REQUIRED")
    absolute = path.absolute()
    if any(p.is_symlink() or p.is_junction() for p in (absolute, *absolute.parents)):
        raise ValueError("LOCAL_PATH_REQUIRED")
    return absolute


def _read(path: Path) -> bytes:
    file = _local(path)
    if not file.is_file() or file.stat().st_size > MAX_SIZE:
        raise ValueError("SAMPLE_SIZE")
    with file.open("rb") as stream:
        return stream.read(MAX_SIZE + 1)


def check(station: str, offline: Path, recovery: Path, link: Path | None = None) -> dict:
    files = {"offline": _read(offline), "recovery": _read(recovery)}
    if link is not None:
        files["link"] = _read(link)
    return _analyze(station, "IMPORT", files)


def main(argv: list[str] | None = None) -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--station", choices=SIZES, required=True)
    cli.add_argument("--scenario", choices=SCENARIOS)
    for name in ("offline", "recovery", "link", "output"):
        cli.add_argument("--" + name, type=Path)
    args = cli.parse_args(argv)
    if args.scenario:
        if args.offline or args.recovery or args.link:
            cli.error("choose either --scenario or input files")
    elif not args.offline or not args.recovery:
        cli.error("supply --offline and --recovery or --scenario")
    try:
        files = {}
        if args.scenario:
            files = _example(args.station, args.scenario)
            report = _analyze(args.station, args.scenario, files)
        else:
            report = check(args.station, args.offline, args.recovery, args.link)
        data = json.dumps(report, ensure_ascii=False, indent=2)
        if args.output:
            target = _local(args.output)
            target.mkdir(parents=True, exist_ok=False)
            for name, raw in files.items():
                with (target / (name + ".csv")).open("xb") as f:
                    f.write(raw)
            with (target / "report.json").open("x", encoding="utf8") as out:
                out.write(data + "\n")
        print(data)
        return 0 if report["passed"] else 1
    except (OSError, ValueError) as exc:
        cli.error(str(exc) if isinstance(exc, ValueError) else "LOCAL_FILE_ERROR")


if __name__ == "__main__":
    raise SystemExit(main())

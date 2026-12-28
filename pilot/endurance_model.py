"""H03 deterministic virtual clock exercise. No real links, footage, files or permissions are changed."""

import argparse
import csv
import io
import json
from collections import Counter, deque
from hashlib import sha256
from pathlib import Path

from edge.capacity import budget
from edge.pilot import config
from pilot.outage import (
    BOOT,
    DAY,
    DURATION,
    GB,
    MB,
    RECOVERY_LIMIT,
    SHIFT,
    _manifest,
    actor,
    roster,
)

SCENARIOS = ("NORMAL", "FLAPPING", "LOW_DISK", "SLOW_UPLINK", "WRONG_RECEIPT", "SHIFT_GAP")
LIMITS = {"orders_per_hour": (1, 100), "uplink_mbps": (1, 100), "free_gb": (2, 1000)}
DEFAULT = {"orders_per_hour": 50, "uplink_mbps": 24, "free_gb": 160}
END = DAY + RECOVERY_LIMIT
# Disconnections are relative to network restoration. The first occurs mid-file on both default plans.
BREAKS = ((7, 127), (1111, 1181), (3607, 3667))
PROFILE = (100, 80, 100, 95)
MARGIN = 67_108_864


def _parameters(station: str, scenario: str, options: dict | None) -> dict:
    if not isinstance(station, str) or station not in DURATION or scenario not in SCENARIOS:
        raise ValueError("INVALID_TRIAL")
    if options is None:
        options = DEFAULT
    if not isinstance(options, dict) or options.keys() != LIMITS.keys():
        raise ValueError("OPTIONS")
    for key, (low, high) in LIMITS.items():
        if type(options[key]) is not int or not low <= options[key] <= high:
            raise ValueError(key)
    plan = dict(options)
    if scenario == "SLOW_UPLINK":
        plan["uplink_mbps"] = 1
    elif scenario == "LOW_DISK":
        plan["free_gb"] = 2
    return plan


def _csv(rows: list[dict]) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue().encode("utf-8-sig")


def _exercise(station: str, scenario: str, options: dict | None) -> tuple[dict, dict[str, bytes]]:
    plan = _parameters(station, scenario, options)
    period = config()["max_offline_seconds"]
    if type(period) is not int or not 600 <= period <= SHIFT or SHIFT % period:
        raise ValueError("PERMIT_WINDOWS")
    permits = roster(station, "NO_HANDOVER" if scenario == "SHIFT_GAP" else "NORMAL", period)
    rate = plan["orders_per_hour"]
    duration = DURATION[station]
    size = duration * MB  # top + side, each 4 Mbit/s
    initial = free = plan["free_gb"] * GB
    total = max(200 * GB, initial)
    longest = max(90 * MB, size * 2)
    floor = max(total // 20, longest + MARGIN)
    required = (24 * rate * size * 13 + 9) // 10 + floor
    uplink = plan["uplink_mbps"] * 125000
    breaks = BREAKS if scenario == "FLAPPING" else ()
    starts = {hour * 3600 + index * 3600 // rate for hour in range(END // 3600) for index in range(rate)}
    # Include every rate change, seal and minute boundary. Network service precedes seals and
    # arrivals at the same timestamp. Unused bandwidth is never carried into the next interval.
    timeline = starts | {t + duration for t in starts if t + duration <= END}
    timeline.update(range(0, END + 1, 60))
    timeline.update(DAY + t for interval in breaks for t in interval)
    rows: list[dict] = []
    samples: list[dict] = []
    windows: list[dict] = []
    queue: deque[dict] = deque()
    active: dict | None = None
    blocked: Counter[str] = Counter()
    quarantined: list[dict] = []
    swapped: dict[str, dict] = {}
    shifts = [dict(number=k + 1, opened=0, rejected=0, waiting=0) for k in range(3)]
    first_empty: int | None = None
    pending = sent = sealed = verified = opened = 0
    outage_count = outage_bytes = 0
    previous = down = reconnects = disconnects = resumes = capacity = 0
    baseline: dict = {}
    stop_arrivals = False

    def submit(t: int) -> dict | None:
        nonlocal free, opened
        slot = t // period * period
        ident, gate = permits.get(slot, ("", None))
        operator = actor(station, t)
        order = f"{station}-{len(rows) + 1:05d}"
        action = budget(total, free, longest, MARGIN, pending)["action"]
        reason = ""
        if action == "STOP" or free - size < floor:
            reason = "NO_SPACE"
        elif gate is None or not gate.can_start(operator, BOOT, t * 1000):
            reason = "NO_TICKET"
        elif active is not None:
            reason = "STATION_BUSY"
        elif t + duration > slot + period:
            reason = "WINDOW_TOO_SHORT"
        row = dict(
            order=order,
            shift=t // SHIFT + 1,
            actor=operator,
            permit=ident,
            start_s=t,
            sealed_s=None,
            capacity_action=action,
            bytes=0,
            segments=0,
            local_sha="",
            remaining=0,
            resumes=0,
            receipt="",
            receipt_sha="",
            receipt_s=None,
            verified_s=None,
            status=reason or "PENDING",
        )
        rows.append(row)
        if t < DAY:
            shifts[t // SHIFT]["rejected" if reason else "opened"] += 1
        if reason:
            blocked[reason] += 1
            return None
        free -= size  # reserve on admission, never recycle an original in the exercise
        opened += 1
        row.update(
            bytes=size,
            segments=2,
            remaining=size,
            sealed_s=t + duration,
            local_sha=_manifest(order, station, t + duration, size),
        )
        return row

    def transfer(begin: int, end: int) -> None:
        nonlocal sent, pending, verified, down, first_empty, reconnects, resumes, disconnects, capacity
        if begin < DAY or end <= begin:
            return
        elapsed = begin - DAY
        for off, on in breaks:
            if elapsed == off:
                disconnects += 1
            if off <= elapsed < on:
                down += end - begin
                return
            if elapsed == on:
                reconnects += 1
                if queue and queue[0]["remaining"] < size:
                    resumes += 1
                    queue[0]["resumes"] += 1
        bandwidth = uplink * PROFILE[(elapsed // 900) % len(PROFILE)] // 100
        quota = (end - begin) * bandwidth
        capacity += quota
        moved = 0
        while quota and queue:
            row = queue[0]
            chunk = min(row["remaining"], quota)
            moved += chunk
            quota -= chunk
            sent += chunk
            row["remaining"] -= chunk
            if row["remaining"]:
                break
            queue.popleft()
            received = begin + (moved + bandwidth - 1) // bandwidth
            # Swap two complete receipts. Both total bytes and the set of all receipt IDs
            # and digests still agree, so only a per-order comparison catches this.
            remote = swapped.get(row["order"], row)
            row.update(
                receipt=remote["order"],
                receipt_s=received,
                receipt_sha=_manifest(remote["order"], station, remote["sealed_s"], remote["bytes"]),
            )
            if row["receipt"] != row["order"] or row["receipt_sha"] != row["local_sha"]:
                row["status"] = "QUARANTINED"
                quarantined.append(row)
            else:
                row.update(status="VERIFIED", verified_s=received)
                pending -= size
                verified += 1
            if pending == 0 and first_empty is None:
                first_empty = received - DAY

    for now in sorted(timeline):
        transfer(previous, now)
        previous = now
        # Stop *admitting* once uploads catch up, including during an in-flight capture.
        # Finish that capture and drain its bytes. Isolated receipts stay pending.
        if now > DAY and not queue:
            stop_arrivals = True
        if active is not None and active["sealed_s"] == now:
            pending += size
            sealed += 1
            queue.append(active)
            active = None
        if now and now <= DAY and now % SHIFT == 0:
            shifts[now // SHIFT - 1]["waiting"] = len(queue)
        if now == DAY:
            outage_count, outage_bytes = sealed, pending
            if not queue:
                stop_arrivals = True
            if scenario == "WRONG_RECEIPT" and len(queue) >= 2:
                first, second = queue[0], queue[1]
                swapped = {first["order"]: second, second["order"]: first}
        if now % 60 == 0:
            oldest = quarantined[0] if quarantined else queue[0] if queue else None
            point = dict(
                time_s=now,
                sealed=sealed,
                verified=verified,
                rejected=sum(blocked.values()),
                quarantined=len(quarantined),
                pending_bytes=pending,
                uploaded_bytes=sent,
                available_bytes=capacity,
                free_bytes=free,
                oldest_s=now - oldest["sealed_s"] if oldest else 0,
                link_down_s=down,
                disconnects=disconnects,
                reconnects=reconnects,
                resumes=resumes,
            )
            samples.append(point)
            if now == DAY:
                baseline = point
            done = stop_arrivals and active is None and not queue and now > DAY
            if now > DAY and (now % 3600 == 0 or done):
                added = (sealed - baseline["sealed"]) * size
                accepted = (verified - baseline["verified"]) * size
                windows.append(
                    dict(
                        hour=len(windows) + 1,
                        elapsed_s=now - baseline["time_s"],
                        link_down_s=down - baseline["link_down_s"],
                        added_bytes=added,
                        verified_bytes=accepted,
                        net_bytes=accepted - added,
                        pending_bytes=pending,
                        oldest_s=point["oldest_s"],
                    )
                )
                baseline = point
            if done:
                break
        if now in starts and not stop_arrivals:
            admitted = submit(now)
            if admitted is not None:
                active = admitted

    if (
        sealed != opened
        or sealed * size != verified * size + pending
        or sum(w["net_bytes"] for w in windows) != outage_bytes - pending
        or sent != sum(row["bytes"] - row["remaining"] for row in rows)
    ):
        raise RuntimeError("ENDURANCE_CONSERVATION")
    issues = list(blocked)
    if initial < required:
        issues.append("INSUFFICIENT_RESERVE")
    if quarantined:
        issues.append("WRONG_RECEIPT")
    if pending:
        issues.append("UNVERIFIED")
    if queue:
        issues.append("RECOVERY_TIMEOUT")
    if opened == outage_count:
        issues.append("NO_RECOVERY_LOAD")
    if scenario == "FLAPPING" and not (disconnects == reconnects == resumes == len(BREAKS)):
        issues.append("RESUME_INCOMPLETE")
    evidence = {"orders": _csv(rows), "samples": _csv(samples), "windows": _csv(windows)}
    metrics = dict(
        plan=plan,
        offline_seconds=DAY,
        network_verified=False,
        outage_count=outage_count,
        outage_bytes=outage_bytes,
        opened=opened,
        recovery_new=opened - outage_count,
        verified=verified,
        rejected=sum(blocked.values()),
        blocked=dict(blocked),
        quarantined=[r["order"] for r in quarantined],
        awaiting=opened - verified,
        pending_bytes=pending,
        uploaded_bytes=sent,
        min_free_bytes=free,
        required_bytes=required,
        first_empty_s=first_empty,
        recovery_seconds=samples[-1]["time_s"] - DAY,
        disconnects=disconnects,
        reconnects=reconnects,
        resumes=resumes,
        sample_count=len(samples),
        shifts=shifts,
        windows=windows,
    )
    metrics.update({f"{k}_sha256": sha256(v).hexdigest() for k, v in evidence.items()})
    status = "未通过" if issues else "通过"
    summary = (
        f"24 小时模拟断网演练{status}。离线封存 {outage_count} 单，复网新增 {opened - outage_count} 单，"
        f"已核验 {verified} 单，待核验 {opened - verified} 单，拒绝开单 {sum(blocked.values())} 次。"
    )
    if "RESUME_INCOMPLETE" in issues:
        summary += (
            f"断连 {disconnects} 次，重连 {reconnects} 次，续传 {resumes} 次，未达到各 {len(BREAKS)} 次的要求。"
            "请调整单量或上行带宽后重试，确保每次断连时都有正在传输的文件。"
        )
    return dict(
        station=station,
        scenario=scenario,
        simulated=True,
        production_open=False,
        field_signed=False,
        passed=not issues,
        issues=issues,
        summary=summary,
        metrics=metrics,
    ), evidence


def run(station: str, scenario: str, options: dict | None = None) -> dict:
    """Return compact metrics. CSV digests bind the report to a reproducible trace."""
    return _exercise(station, scenario, options)[0]


def export(folder: Path, station: str, scenario: str, options: dict | None = None) -> dict:
    report, evidence = _exercise(station, scenario, options)
    folder.mkdir(parents=True, exist_ok=False)
    for name, data in evidence.items():
        (folder / f"{name}.csv").write_bytes(data)
    (folder / "report.json").write_bytes(json.dumps(report, ensure_ascii=False, indent=2).encode())
    return report


def verify(folder: Path) -> dict:
    """Replay from recorded inputs and compare the complete timelines, not only their totals."""
    try:
        report = json.loads((folder / "report.json").read_bytes())
        expected, evidence = _exercise(report["station"], report["scenario"], report["metrics"]["plan"])
        if json.dumps(report, sort_keys=True) != json.dumps(expected, sort_keys=True):
            raise ValueError("REPORT_MISMATCH")
        for name, data in evidence.items():
            if (folder / f"{name}.csv").read_bytes() != data:
                raise ValueError(f"{name.upper()}_MISMATCH")
        return expected
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("REPORT_FORMAT") from exc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    destination = parser.add_mutually_exclusive_group(required=True)
    destination.add_argument("--output", type=Path)
    destination.add_argument("--verify", type=Path)
    parser.add_argument("--station", choices=tuple(DURATION), default="ST-03")
    parser.add_argument("--scenario", choices=SCENARIOS, default="NORMAL")
    for name, value in DEFAULT.items():
        parser.add_argument(f"--{name.replace('_', '-')}", default=value, type=int)
    args = parser.parse_args()
    try:
        if args.verify is not None:
            result = verify(args.verify)
        else:
            result = export(
                args.output, args.station, args.scenario, {k: getattr(args, k) for k in DEFAULT}
            )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

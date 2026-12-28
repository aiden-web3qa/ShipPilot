"""Bounded virtual-day experiment. Never issue a real shift permit or claim physical uptime."""

import argparse
import csv
import json
from base64 import b64encode
from collections import Counter, deque
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core.common import digest, utc
from edge.capacity import budget
from edge.pilot import config
from edge.ticket import Offline
from pilot.backlog import DAY, SHIFT, analyze_sample, staffing

GB = 1_000_000_000
MB = 1_000_000
RECOVERY_LIMIT = 12 * 3600
SCENARIOS = (
    "NORMAL",
    "NO_RENEWAL",
    "NO_HANDOVER",
    "LOW_DISK",
    "SLOW_UPLINK",
    "UNDERSTAFFED",
    "WRONG_RECEIPT",
)
DURATION = {"ST-03": 45, "RC-02": 60}
LIMITS = {
    "orders_per_hour": (1, 120),
    "uplink_mbps": (1, 100),
    "free_gb": (2, 1000),
    "review_per_hour": (0, 200),
}
DEFAULT = {"orders_per_hour": 50, "uplink_mbps": 24, "free_gb": 160, "review_per_hour": 60}
BOOT = "PILOT-SIM-ONLY"
BASE = datetime(2026, 1, 1, tzinfo=UTC)


def parameters(station, scenario, options):
    if not isinstance(station, str) or station not in DURATION or scenario not in SCENARIOS:
        raise ValueError("INVALID_TRIAL")
    if options is None:
        options = {}
    if not isinstance(options, dict) or any(k not in LIMITS for k in options):
        raise ValueError("OPTIONS")
    for k, v in options.items():
        if type(v) is not int or not LIMITS[k][0] <= v <= LIMITS[k][1]:
            raise ValueError(k)
    plan = DEFAULT | options
    if scenario == "LOW_DISK":
        plan["free_gb"] = 2
    elif scenario == "SLOW_UPLINK":
        plan.update(uplink_mbps=1, orders_per_hour=50)
    elif scenario == "UNDERSTAFFED":
        plan["review_per_hour"] = min(30, plan["orders_per_hour"] - 1)
    return plan


def eta_seconds(backlog_bytes: int, uplink_bytes_s: int, new_bytes_s: int):
    if min(backlog_bytes, uplink_bytes_s, new_bytes_s) < 0:
        raise ValueError("THROUGHPUT")
    net = uplink_bytes_s - new_bytes_s
    if backlog_bytes == 0:
        return 0
    return (backlog_bytes + net - 1) // net if net > 0 else None


def actor(station, second):
    return f"sim-{station}-{1 + second // SHIFT}"


def roster(station, scenario, period):
    """Synthetic signed windows only. No change to the online-only production issuer."""
    signer = Ed25519PrivateKey.generate()
    cfg = digest(config())
    permits = {}
    for begin in range(0, DAY + RECOVERY_LIMIT, period):
        if (scenario == "NO_RENEWAL" and 0 < begin < DAY) or (
            scenario == "NO_HANDOVER" and SHIFT <= begin < 2 * SHIFT
        ):
            continue
        b = dict(
            tenant_id="DEMO",
            warehouse_id="WH1",
            station_id=station,
            actor_id=actor(station, begin),
            shift_ticket_id=str(UUID(int=begin + 1 + (1 if station == "ST-03" else 2) * 10**8)),
            config_sha256=cfg,
            key_id="shift-1",
            allowed_actions=["CAPTURE", "SEAL", "ABORT"],
            not_before=utc(BASE + timedelta(seconds=begin)),
            expires_at=utc(BASE + timedelta(seconds=begin + period)),
        )
        gate = Offline(signer.public_key(), "DEMO", station, BOOT, cfg)
        packet = dict(
            body=b,
            server_time=b["not_before"],
            signature_b64=b64encode(signer.sign(rfc8785.dumps(b))).decode(),
        )
        gate.install(packet, begin * 1000)
        permits[begin] = (b["shift_ticket_id"], gate)
    return permits


def _manifest(order, station, sealed, size):
    # Segment descriptors model two viewpoints, not the contents of physical files.
    descriptor = f"SIM|{station}|{order}|{sealed}|{size}|top|side|v1"
    return sha256(descriptor.encode("ascii")).hexdigest()


def simulate(station: str, scenario: str, options: dict | None = None) -> tuple[dict, list[dict]]:
    plan = parameters(station, scenario, options)
    rate = plan["orders_per_hour"]
    review = staffing(rate, plan["review_per_hour"])
    period = config()["max_offline_seconds"]
    if type(period) is not int or not 600 <= period <= SHIFT or SHIFT % period:
        raise ValueError("PERMIT_WINDOWS")
    permits = roster(station, scenario, period)
    duration = DURATION[station]
    size = duration * MB  # two simultaneous 4 Mbit/s video streams
    longest = max(90 * MB, 2 * size)
    free = initial = plan["free_gb"] * GB
    total = max(200 * GB, initial)
    margin = 67_108_864
    uplink = plan["uplink_mbps"] * 125000
    ingress = (size * rate + 3599) // 3600
    queue: deque[dict] = deque()
    rows: list[dict] = []
    pending = 0
    sent = 0
    cursor = DAY
    drained_at = None
    last_seal = 0
    blocked: Counter[str] = Counter()
    alerts: dict[str, int] = {}
    shifts = [dict(number=k + 1, opened=0, rejected=0, waiting=0) for k in range(3)]

    def flush(until):
        nonlocal sent, pending, cursor, drained_at
        if until <= cursor:
            return
        quota = (until - cursor) * uplink
        moved = 0
        while quota and queue:
            row = queue[0]
            progress = min(quota, row["remaining"])
            quota -= progress
            row["remaining"] -= progress
            sent += progress
            moved += progress
            if row["remaining"]:
                break
            queue.popleft()
            verified_at = cursor + (moved + uplink - 1) // uplink
            remote = row["order"]
            if scenario == "WRONG_RECEIPT" and row["seq"] in (1, 2):
                remote = f"{station}-{3 - row['seq']:05d}"
            row.update(
                receipt=remote,
                verified_s=verified_at,
                receipt_sha=_manifest(remote, station, row["sealed_s"], row["bytes"]),
            )
            if remote != row["order"] or row["receipt_sha"] != row["local_sha"]:
                row["status"] = "QUARANTINED"
            else:
                row["status"] = "VERIFIED"
                pending -= row["bytes"]
            if not queue and drained_at is None:
                drained_at = verified_at - DAY
        cursor = until

    def submit(second):
        nonlocal last_seal, free, pending
        n = len(rows) + 1
        key = f"{station}-{n:05d}"
        period_start = (second // period) * period
        ident, gate = permits.get(period_start, ("", None))
        when = second // SHIFT
        row = dict(
            seq=n,
            order=key,
            phase="OFFLINE" if second < DAY else "RECOVERY",
            shift=when + 1,
            actor=actor(station, second),
            permit=ident,
            start_s=second,
            sealed_s=None,
            segments=0,
            bytes=0,
            remaining=0,
            receipt="",
            local_sha="",
            receipt_sha="",
            verified_s=None,
            status="PENDING",
        )
        rows.append(row)
        action = budget(total, free, longest, margin, pending, ingress)["action"]
        if action != "NORMAL":
            alerts.setdefault(action, second)
        reason = None
        if gate is None or not gate.can_start(row["actor"], BOOT, second * 1000):
            reason = "NO_TICKET"
        elif second < last_seal:
            reason = "STATION_BUSY"
        elif second + duration > period_start + period:
            reason = "WINDOW_TOO_SHORT"
        if action == "STOP":
            reason = "NO_SPACE"
        if reason:
            row["status"] = reason
            blocked[reason] += 1
            if when < 3:
                shifts[when]["rejected"] += 1
            return
        last_seal = second + duration
        # The capture interval is half open. Only frames up to last_seal-1 ms are included.
        row.update(
            sealed_s=last_seal,
            local_sha=_manifest(key, station, last_seal, size),
            bytes=size,
            segments=2,
            remaining=size,
        )
        if when < 3:
            shifts[when]["opened"] += 1
        free -= size
        flush(last_seal)
        queue.append(row)
        pending += size

    for hour in range(24):
        for index in range(rate):
            submit(hour * 3600 + index * 3600 // rate)
        if (hour + 1) % 8 == 0:
            shifts[hour // 8]["waiting"] = len(queue)
    outage_count = len(queue)
    outage_bytes = pending
    eta = eta_seconds(pending, uplink, ingress)
    # Continue admitting new captures during network recovery, with no deletion of local originals.
    checks = []
    for hour in range(RECOVERY_LIMIT // 3600):
        if not queue:
            break
        start = DAY + hour * 3600
        before = pending
        prev_verified = sent
        prev_free = free
        for index in range(rate):
            second = start + index * 3600 // rate
            flush(second)
            if not queue:
                break
            submit(second)
            if drained_at is not None:
                # First empty queue occurred while a camera was recording. Finish its
                # pending transfer before final accounting, without admitting more work.
                if queue:
                    flush(
                        min(DAY + RECOVERY_LIMIT, cursor + (queue[0]["remaining"] + uplink - 1) // uplink)
                    )
                break
        if queue:
            flush(start + 3600)
        checks.append(
            dict(
                hour=hour + 1,
                bytes_sent=sent - prev_verified,
                added_bytes=prev_free - free,
                pending_bytes=pending,
                net_drain=before - pending,
            )
        )
    opened = sum(1 for r in rows if r["bytes"])
    verified = sum(1 for r in rows if r["status"] == "VERIFIED")
    wrong = [r["order"] for r in rows if r["status"] == "QUARANTINED"]
    if pending != sum(r["bytes"] for r in rows if r["status"] in ("QUARANTINED", "PENDING")):
        raise RuntimeError("BYTE_BALANCE")
    problems = []
    if blocked.get("NO_TICKET") or blocked.get("WINDOW_TOO_SHORT"):
        problems.append("许可缺失、过期或时间不足，暂停新单并核对交班人员")
    if blocked.get("STATION_BUSY"):
        problems.append("到达速度超过单台录像节拍，需分流到备用工位")
    if "NO_SPACE" in blocked:
        problems.append("空间不足，停止新单并保留原件，切换备用工位")
    if uplink <= ingress:
        problems.append("补传速度不及新增写入，需限流或提高有效上行")
    if wrong:
        problems.append("两份模拟回执与本地清单不符，已隔离并保留原件")
    if queue:
        problems.append("复网观察期结束仍有待传，不能判定追赶完成")
    # The station stops at either reserve threshold. Show the same requirement
    # that is used for admission, including the 5% disk floor.
    reserve_floor = max(longest + margin, total // 20)
    safe_bytes = max(0, initial - reserve_floor)
    planned_with_margin = (24 * rate * size * 13 + 9) // 10 + reserve_floor
    if initial < planned_with_margin:
        problems.append("可用空间未覆盖离线峰值与 30% 波动余量，需降低放单量")
    h03 = not problems
    if not review["ok"]:
        problems.append("人工复核能力不足，减少放单并增派复核人员")
    # Allow 12 more hours of concurrent production to drain a full 24-hour queue.
    max_rate = min(
        3600 // duration,
        plan["review_per_hour"],
        (uplink * 3600) // (3 * size),
        safe_bytes * 10 // (36 * 13 * size),
    )
    if scenario in ("NO_RENEWAL", "NO_HANDOVER", "WRONG_RECEIPT") or blocked.get("NO_TICKET"):
        max_rate = 0
    while max_rate:
        # Arrivals are rounded down to whole seconds. If the queue has already
        # drained before the last slot, that capture will not start. Otherwise
        # it must both seal and finish uploading before the recovery deadline.
        last_slot = (3600 + max_rate - 1) // max_rate
        prior_bytes = (36 * max_rate - 1) * size
        if prior_bytes <= (RECOVERY_LIMIT - last_slot) * uplink or (last_slot - duration) * uplink >= size:
            break
        max_rate -= 1
    metrics = dict(
        h03_passed=h03,
        h08_passed=review["ok"],
        plan=plan,
        station=station,
        duration_s=duration,
        segment_count=opened * 2,
        offline_seconds=DAY,
        network_verified=False,
        current_ticket_seconds=period,
        simulated_permits=sum(t < DAY for t in permits),
        outage_count=outage_count,
        outage_bytes=outage_bytes,
        initial_free_bytes=initial,
        min_free_bytes=free,
        longest_bytes=longest,
        reserve_bytes=margin,
        planned_with_margin_bytes=planned_with_margin,
        alerts=alerts,
        shifts=shifts,
        manual=review,
        blocked=dict(blocked),
        opened=opened,
        verified=verified,
        recovery_new=opened - outage_count,
        quarantined=wrong,
        awaiting=len(queue),
        pending_bytes=pending,
        uploaded_bytes=sent,
        predicted_clear_s=eta,
        first_empty_s=None if wrong else drained_at,
        net_bytes_s=uplink - ingress,
        recovery=checks,
        recommended_per_hour=max_rate,
        recommended_run=dict(
            station=station, scenario="NORMAL", options=plan | {"orders_per_hour": max_rate}
        )
        if max_rate
        else None,
        field_approved=False,
    )
    return dict(
        station=station,
        scenario=scenario,
        simulated=True,
        passed=not problems,
        summary="虚拟断网、跨班补传和人工容量检查通过。"
        if not problems
        else "模拟演练出现阻断项，请先处理再复测。",
        metrics=metrics,
        issues=problems,
    ), rows


def run(station: str, scenario: str, options: dict | None = None) -> dict:
    return simulate(station, scenario, options)[0]


def export(folder: Path, station: str, scenario: str, options: dict | None = None) -> dict:
    result, rows = simulate(station, scenario, options)
    folder.mkdir(parents=True, exist_ok=True)
    stem = station + "-" + scenario
    with (folder / (stem + ".csv")).open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=tuple(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    (folder / (stem + ".json")).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", "utf8")
    return result


def main():
    p = argparse.ArgumentParser()
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--sample", type=Path)
    mode.add_argument("--out", type=Path)
    p.add_argument("--station", choices=tuple(DURATION))
    p.add_argument("--scenario", choices=SCENARIOS, default="NORMAL")
    for name in LIMITS:
        p.add_argument("--" + name.replace("_", "-"), type=int)
    args = p.parse_args()
    options = {k: v for k, v in vars(args).items() if k in LIMITS and v is not None}
    try:
        if args.sample:
            if args.station or options or args.scenario != "NORMAL":
                p.error("select either a local CSV or a simulation")
            results = [analyze_sample(args.sample)]
        else:
            results = [
                export(args.out, station, args.scenario, options)
                for station in ([args.station] if args.station else DURATION)
            ]
    except (ValueError, OSError, csv.Error) as exc:
        p.error(str(exc))
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

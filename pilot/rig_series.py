"""Repeat a bounded sequence of local capture profiles. Keep every attempt, including failures."""

import argparse
import csv
import json
from pathlib import Path
from uuid import uuid4

from core.common import digest, now, utc
from pilot import rig, rig_io, rig_video

STATIONS = ("ST-03", "RC-02")
FIELDS = [
    "工位",
    "并发路数",
    "已测轮数",
    "失败轮数",
    "最慢首帧毫秒",
    "最低帧率",
    "最大标记偏差毫秒",
    "缺帧区间",
    "串单帧",
    "模拟补传字节",
    "最慢锁重毫秒",
    "最大称量误差克",
]


def valid(ok):
    if not ok:
        raise ValueError("INCOMPLETE_SERIES")


def plan(rounds, seconds):
    valid(type(rounds) is int and 1 <= rounds <= 20 and type(seconds) is int and 2 <= seconds <= 60)
    return [(n, site, count) for n in range(1, rounds + 1) for site in STATIONS for count in rig.CHANNELS]


def assess(doc):
    valid(
        doc["format"] == "rig-series/1"
        and doc["simulated"] is True
        and doc["field_signed"] is False
        and doc["production_open"] is False
    )
    sequence = plan(doc["rounds"], doc["seconds"])
    valid(len(sequence) == len(doc["attempts"]))
    groups: dict = {}
    for (n, station, channels), entry in zip(sequence, doc["attempts"], strict=True):
        valid((entry["round"], entry["station"], entry["channels"]) == (n, station, channels))
        io, video = entry["io"], entry["video"]
        for report in (io, video):
            valid(
                report["station"] == station
                and report["scenario"] == "NORMAL"
                and report["simulated"] is True
                and report["production_open"] is False
                and report["field_signed"] is False
                and type(report["passed"]) is bool
            )
        valid(video["channels"] == channels)
        m = video["metrics"]
        if video["passed"]:
            valid(
                (m["width"], m["height"], m["fps"]) == (1920, 1080, 10)
                and m["frames_per_channel"] == 10 * doc["seconds"]
                and m["upload_kbps"] >= 21600
                and m["upload_target_mbps"] == 24
                and m["upload_kbps"] == round(m["upload_bytes"] * 8 / max(1, m["upload_ms"]))
                and not video["issues"]
                and m["upload_verified"] is True
                and m["upload_bytes"] == 3_000_000 * doc["seconds"]
                and m["gap_count"] == m["foreign_frames"] == 0
                and m["worst_first_ms"] <= 1000
                and m["worst_offset_ms"] <= 200
                and len(m["streams"]) == channels
                and all(
                    s["passed"] is True
                    and not s["issues"]
                    and not s["gaps"]
                    and s["foreign_frames"] == 0
                    and 0 <= s["first_ms"] <= m["worst_first_ms"]
                    and 0 <= s["max_offset_ms"] <= m["worst_offset_ms"]
                    and s["frames"] == m["frames_per_channel"]
                    and s["channel"] == i
                    and s["actual_fps_x100"] >= 900
                    for i, s in enumerate(m["streams"], 1)
                )
            )
            valid(
                m["encoded_bytes"] == sum(s["bytes"] for s in m["streams"])
                and m["worst_first_ms"] == max(s["first_ms"] for s in m["streams"])
                and m["worst_offset_ms"] == max(s["max_offset_ms"] for s in m["streams"])
            )
        if io["passed"]:
            serial_metrics = io["metrics"]
            points = serial_metrics["calibration"]
            valid(
                all(serial_metrics[k] is True for k in ("binding_ok", "scanner_ok", "scale_ok"))
                and not io["issues"]
                and len(points) == 6
                and [(s["reference_g"], s["position"]) for s in points]
                == [(g, p) for g in (500, 2280, 4800) for p in ("中心", "偏载")]
                and serial_metrics["max_error_g"] == max(abs(s["error_g"]) for s in points)
                and serial_metrics["worst_lock_ms"] == max(s["lock_ms"] for s in points)
                and all(
                    item["passed"]
                    and item["locked_g"] - item["reference_g"] == item["error_g"]
                    and item["zero_before"]
                    and item["zero_after"]
                    and abs(item["error_g"]) <= 2
                    for item in points
                )
            )
        groups.setdefault((station, channels), []).append(entry)
    rows = []
    for (site, count), items in groups.items():
        videos = [item["video"]["metrics"] for item in items]
        serial = [item["io"]["metrics"] for item in items]
        failures = sum(not (item["io"]["passed"] and item["video"]["passed"]) for item in items)

        def metric(values, k, fn=max):
            values = [m.get(k) for m in values]
            return fn(values) if None not in values else None

        fps = [s["actual_fps_x100"] for m in videos for s in m.get("streams", [])]
        rows.append(
            [
                site,
                count,
                len(items),
                failures,
                metric(videos, "worst_first_ms"),
                min(fps) / 100 if len(fps) == len(items) * count else None,
                metric(videos, "worst_offset_ms"),
                metric(videos, "gap_count", sum),
                metric(videos, "foreign_frames", sum),
                metric(videos, "upload_bytes", sum),
                metric(serial, "worst_lock_ms"),
                metric(serial, "max_error_g"),
            ]
        )
    return rows


def check(report):
    doc = {k: v for k, v in report.items() if k != "sha256"}
    valid(digest(doc) == report["sha256"])
    rows = assess(doc)
    valid(rows == doc["rows"] and doc["passed"] is all(row[3] == 0 for row in rows))
    return doc["passed"]


def run(folder, rounds, seconds):
    tasks = plan(rounds, seconds)
    folder.mkdir(parents=True, exist_ok=False)
    attempts: list = []
    doc = dict(
        format="rig-series/1",
        run_id=str(uuid4()),
        started=utc(now()),
        rounds=rounds,
        seconds=seconds,
        simulated=True,
        field_signed=False,
        production_open=False,
        attempts=attempts,
    )
    # A stopped run retains all completed trials but never a positive summary.
    with (folder / "attempts.jsonl").open("x", encoding="utf8") as log:
        for n, station, count in tasks:
            trial = dict(
                round=n,
                station=station,
                channels=count,
                at=utc(now()),
                io=rig_io.check(station, "NORMAL"),
                video=rig_video.check(station, count, "NORMAL", seconds=seconds),
            )
            attempts.append(trial)
            log.write(json.dumps(trial, ensure_ascii=False) + "\n")
            log.flush()
    rows = assess(doc)
    with (folder / "profiles.csv").open("x", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(FIELDS)
        writer.writerows(rows)
    doc.update(rows=rows, fields=FIELDS, ended=utc(now()), passed=all(row[3] == 0 for row in rows))
    report = dict(doc, sha256=digest(doc))
    with (folder / "series.json").open("x", encoding="utf8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--output", type=Path)
    group.add_argument("--verify", type=Path)
    parser.add_argument("--rounds", default=2, type=int)
    parser.add_argument("--seconds", default=5, type=int)
    args = parser.parse_args()
    try:
        if args.verify:
            report = json.loads(args.verify.read_bytes())
        else:
            report = run(args.output, args.rounds, args.seconds)
        passed = check(report)
    except (OSError, ValueError, KeyError, IndexError, AttributeError, TypeError) as e:
        raise SystemExit("无法生成或核对记录。请检查轮数、时长、全新输出目录和完整报告。") from e
    print("PASS" if passed else "FAIL", len(report["attempts"]), report["sha256"])
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

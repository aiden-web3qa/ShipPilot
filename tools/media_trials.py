"""Run all synthetic camera profiles. Never exclude a failed scan."""

import csv
import json
import shutil
import tempfile
from pathlib import Path
from statistics import median

from edge.media.capture import record_trial
from edge.media.probe import ffprobe, keyframe_trial


def main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--dest", type=Path, default=Path("artifacts/media"))
    dest = parser.parse_args().dest
    dest.mkdir(exist_ok=True, parents=True)
    rows = []
    summary = {}
    for warm in [False, True]:
        for channels in [1, 2]:
            group = ("warm" if warm else "cold") + str(channels)
            for i in range(100):
                label = "AB"[i % 2]
                row: dict = dict(
                    profile=group,
                    scan=i + 1,
                    label=label,
                    channels=channels,
                    t0="",
                    first_ms="",
                    t1="",
                    latency_ms="",
                    decoded=0,
                    bytes=0,
                    status="FAILED",
                    error="",
                )
                try:
                    with tempfile.TemporaryDirectory() as tmp:
                        root = Path(tmp)
                        report = record_trial(root, label, channels, warm, frames=5)
                        clips = report.pop("clips")
                        row.update(report)
                        row["decoded"] = sum(r["frames"] for r in clips)
                        row["bytes"] = sum(r["size_bytes"] for r in clips)
                        if i < 2:
                            for view, r in enumerate(clips):
                                src = root / r["file"]
                                out = dest / f"{group}-{label}-{view}.ts"
                                shutil.copyfile(src, out)
                                data = ffprobe(out)
                                if not data["frames"][0]["key_frame"] or len(data["frames"]) != 5:
                                    raise ValueError("decode")
                                out.with_suffix(".json").write_text(
                                    json.dumps(data, indent=2), encoding="utf8"
                                )
                        row["status"] = "OK" if row["latency_ms"] <= 1000 else "TIMEOUT"
                except Exception as e:
                    row["status"] = "DECODE" if isinstance(e, ValueError) else "FAILED"
                    row["error"] = type(e).__name__ + ":" + str(e)[:60]
                rows.append(row)
            samples = rows[-100:]
            times = sorted(r["latency_ms"] for r in samples if isinstance(r["latency_ms"], (float, int)))
            result: dict = {
                v: sum(r["status"] == v for r in samples) for v in ("OK", "TIMEOUT", "DECODE", "FAILED")
            }
            if times:
                result.update(
                    p50_ms=median(times), p95_ms=times[(95 * len(times) - 1) // 100], max_ms=max(times)
                )
            summary[group] = result
            print(group, result, flush=True)
    with (dest / "latencies.csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    summary["gop2"] = keyframe_trial(dest)
    (dest / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf8")
    if any(r["status"] != "OK" for r in rows):
        raise SystemExit(1)


if __name__ == "__main__":
    main()

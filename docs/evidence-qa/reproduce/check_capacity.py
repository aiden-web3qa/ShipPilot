import hashlib
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path.cwd()))
from pilot.outage import DAY, RECOVERY_LIMIT, simulate

folder = Path("artifacts/extra-check")
folder.mkdir(exist_ok=True, parents=True)
dataset = []
for station, speeds in [
    ("ST-03", [1, 2, 3, 4, 6, 12, 15, 17, 18, 19, 20, 21, 22, 23, 24, 25, 100]),
    ("RC-02", [1, 2, 4, 6, 12, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 100]),
]:
    for speed in speeds:
        dataset.append(
            (
                station,
                "NORMAL",
                dict(orders_per_hour=1, free_gb=400, review_per_hour=200, uplink_mbps=speed),
            )
        )
    for gb in [2, 10, 11, 12, 13, 14, 20, 40, 60, 79, 80, 81, 100, 159, 160, 200, 1000]:
        dataset.append(
            (station, "NORMAL", dict(orders_per_hour=50, free_gb=gb, review_per_hour=200, uplink_mbps=24))
        )
    for scenario in (
        "NO_RENEWAL",
        "NO_HANDOVER",
        "LOW_DISK",
        "SLOW_UPLINK",
        "UNDERSTAFFED",
        "WRONG_RECEIPT",
    ):
        dataset.append((station, scenario, {}))
    for rate, staff in [(120, 200), (1, 0), (1, 1), (2, 1), (7, 7), (7, 6), (50, 50), (50, 49), (50, 51)]:
        dataset.append((station, "NORMAL", dict(orders_per_hour=rate, review_per_hour=staff)))


def check(m, rows):
    assert m["opened"] == m["verified"] + m["awaiting"] + len(m["quarantined"])
    assert sum(r["bytes"] for r in rows) == m["initial_free_bytes"] - m["min_free_bytes"]
    assert sum(r["bytes"] - r["remaining"] for r in rows) == m["uploaded_bytes"]
    assert sum(r["bytes"] for r in rows if r["status"] in ("QUARANTINED", "PENDING")) == m["pending_bytes"]
    assert sum(r["net_drain"] for r in m["recovery"]) == m["outage_bytes"] - m["pending_bytes"]
    assert sum(r["added_bytes"] for r in m["recovery"]) == sum(
        r["bytes"] for r in rows if r["phase"] == "RECOVERY"
    )
    assert all(r["verified_s"] is None or DAY <= r["verified_s"] <= DAY + RECOVERY_LIMIT for r in rows)
    assert all(
        r["status"] != "VERIFIED" or (r["order"] == r["receipt"] and r["local_sha"] == r["receipt_sha"])
        for r in rows
    )
    assert m["manual"]["pending"] == 24 * max(
        m["plan"]["orders_per_hour"] - m["plan"]["review_per_hour"], 0
    )
    assert m["manual"]["ok"] == (m["plan"]["orders_per_hour"] <= m["plan"]["review_per_hour"])
    assert not m["network_verified"] and not m["field_approved"]


out = []
bad = []
for station, sc, opts in dataset:
    d, rows = simulate(station, sc, opts)
    m = d["metrics"]
    check(m, rows)
    rec = m["recommended_per_hour"]
    item = dict(
        station=station,
        scenario=sc,
        plan=m["plan"],
        trial=d["passed"],
        recommended=rec,
        opened=m["opened"],
        verified=m["verified"],
        pending_bytes=m["pending_bytes"],
    )
    if rec:
        cfg = m["plan"] | dict(orders_per_hour=rec)
        if "recommended_run" in m:
            assert m["recommended_run"] == dict(station=station, scenario="NORMAL", options=cfg)
        v, rows = simulate(station, "NORMAL", cfg)
        check(v["metrics"], rows)
        item.update(
            replay=v["passed"], replay_pending=v["metrics"]["pending_bytes"], replay_issues=v["issues"]
        )
        if not v["passed"]:
            bad.append(item)
    out.append(item)
    time.sleep(0.012)
meta = dict(
    cases=len(out),
    replays=sum("replay" in row for row in out),
    bad=len(bad),
    bad_rows=bad,
    source=hashlib.sha256(Path("pilot/outage.py").read_bytes()).hexdigest(),
)
(folder / "capacity.json").write_text(
    json.dumps(dict(meta=meta, rows=out), indent=2, ensure_ascii=False), "utf-8"
)
print(meta["cases"], meta["replays"], meta["bad"])
if bad:
    raise SystemExit(1)

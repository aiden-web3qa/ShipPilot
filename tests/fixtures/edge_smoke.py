"""Python 3.12. 仅用内存 SQLite 和合成读数。"""

import json
import sqlite3
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from statistics import median

BASE = Path(__file__).resolve().parent
CFG = json.loads(next(BASE.glob("03-*.json")).read_text("utf8"))["lock_demo"]


def check(ok, label):
    if not ok:
        raise ValueError(label)
    print("PASS", label)


def reject(db, stmt):
    try:
        db.execute(stmt)
    except sqlite3.IntegrityError:
        return True
    return False


def detect(rows):
    # 输入为已解析、已过零点检查的整克测试序列。设备去皮、过载和封箱事件由适配层另行处理。
    last = None
    win = []
    seen = set()
    locked = None
    bad = 0
    log = []
    for i, (seq, t, g, stable) in enumerate(rows, 1):
        if seq in seen:
            continue
        seen.add(seq)
        if last is not None and (t <= last or t - last > CFG["max_gap_ms"]):
            win = []
            bad = 0
            if locked is not None:
                log.append(("lost", i, locked))
                locked = None
        last = t
        if locked is not None:
            bad = bad + 1 if abs(g - locked) > CFG["revoke_over_g"] else 0
            if bad >= CFG["revoke_count"]:
                log.append(("revoke", i, locked))
                locked = None
                win = []
                bad = 0
            continue
        if not stable:
            win = []
            continue
        win.append((t, g))
        win = win[-CFG["samples"] :]
        if len(win) < CFG["samples"] or t - win[0][0] < CFG["min_span_ms"]:
            continue
        nums = [a[1] for a in win]
        m = median(nums)
        if m < CFG["min_load_g"] or max(abs(x - m) for x in nums) > CFG["max_abs_deviation_g"]:
            continue
        if abs(median(nums[:3]) - median(nums[-3:])) > CFG["max_median_drift_g"]:
            continue
        d = Decimal(CFG["scale_resolution_g"])
        locked = int((Decimal(str(m)) / d).quantize(Decimal(1), rounding=ROUND_HALF_UP) * d)
        log.append(("lock", i, locked))
    return log


def run():
    db = sqlite3.connect(":memory:")
    try:
        for f in (BASE.parents[1] / "db/edge/011.sql", BASE.parents[1] / "db/edge/012.sql"):
            db.executescript(f.read_text("utf8"))
        check(
            db.execute("pragma user_version").fetchone() == (12,)
            and db.execute("pragma foreign_keys").fetchone() == (1,),
            "schema and FK",
        )
        db.execute("INSERT INTO local_session VALUES ('A','s','st','e','box','b',1,1,'RECORDING')")
        db.execute("INSERT INTO sample VALUES('A','s',1,1,99,100,100,2280000,1,1)")
        check(
            reject(db, "INSERT INTO sample VALUES('A','s',2,1,99,200,200,2280000,1,1)"), "device sequence"
        )
        db.execute(
            "INSERT INTO local_weight VALUES('A','s',1,1,NULL,2280000,180000,300000,0,1800000,'tare')"
        )
        check(
            reject(
                db,
                "INSERT INTO local_weight VALUES('A','s',2,1,NULL,2280000,180000,300000,0,1800000,'tare')",
            ),
            "one current weight",
        )
        db.execute("UPDATE local_weight SET invalidated_seq=4 WHERE session_id='s'")
        check(
            reject(
                db,
                "INSERT INTO local_weight VALUES('A','s',2,1,NULL,2280000,180000,300000,0,1500000,'tare')",
            ),
            "net mismatch",
        )
        db.execute("INSERT INTO local_weight VALUES('A','s',2,1,NULL,2280000,NULL,300000,0,NULL,NULL)")
        check(not db.execute("pragma foreign_key_check").fetchall(), "unknown tare")
    finally:
        db.close()
    g = [2251, 2306, 2268, 2280, 2281, 2279, 2280, 2280, 2281, 2280, 2279, 2280, 2280]
    seq = [(i, i * 100, v, True) for i, v in enumerate(g + [2300] * 3, 1)]
    check(detect(seq) == [("lock", 13, 2280), ("revoke", 16, 2280)], "T04-01/02")
    check(not detect([(n, t + (600 if n > 8 else 0), w, b) for n, t, w, b in seq[:13]]), "T04-04")
    check(not detect([seq[4]] * 10) and not detect([(j, 3 * j, 2280, True) for j in range(10)]), "T04-05")
    check(detect([(j, 100 * j, 2280 + j % 2, True) for j in range(10)]) == [("lock", 10, 2281)], "tie up")
    print("PASS 9 local examples. No device used.")


if __name__ == "__main__":
    run()

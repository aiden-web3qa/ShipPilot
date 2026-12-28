"""Fixed acceptance sequence for RC-02. No hardware configuration or assignments accepted."""

from uuid import uuid4

from pilot.field_record import require
from pilot.rc_log import ReturnLog, verify_run
from pilot.rc_service import ReturnService

PLAN = (
    ("发货标签误扫", dict(fault="WRONG_BARCODE"), "WRONG_BARCODE"),
    ("校准时秤断连", dict(fault="SCALE_DISCONNECT"), "SCALE_DISCONNECT"),
    ("普通箱退件", {}, ""),
    ("俯拍缺帧", dict(visual="FRAME_GAP"), "CAMERA_CHECK"),
    ("扫码后秤断连", dict(fault="PARCEL_DISCONNECT"), "SCALE_DISCONNECT"),
    ("冰袋箱退件", dict(package="冰袋箱", light="晚间"), ""),
)


def check_item(report, params, code):
    for key, default in dict(fault="NORMAL", visual="NORMAL", package="普通箱", light="早间").items():
        require(report[key] == params.get(key, default), "UNEXPECTED_INPUT")
    if code:
        serial = report["serial"]
        camera = report["camera"]
        if code == "CAMERA_CHECK":
            require(
                report["scanned"]
                and serial["passed"]
                and not camera["passed"]
                and set(report["files"]) == {"top.ts", "side.ts"}
                and len(camera["streams"]) == 2,
                "EXPECTED_GAP",
            )
            top, side = camera["streams"]
            require(
                top["role"] == "top"
                and top["frames"] == 19
                and top["max_gap_ms"] == 200
                and top["issues"] == ["录像中断或缺帧"]
                and not top["passed"]
                and side["role"] == "side"
                and side["passed"]
                and side["frames"] == 20
                and not side["issues"]
                and report["issues"] == ["CAMERA_CHECK", "俯拍主路 · 录像中断或缺帧"],
                "EXPECTED_GAP",
            )
        elif params["fault"] == "PARCEL_DISCONNECT":
            require(
                report["scanned"]
                and serial["failed_step"] == "PARCEL"
                and serial["issues"] == [code]
                and camera["passed"]
                and set(report["files"]) == {"top.ts", "side.ts"}
                and report["issues"] == ["SERIAL_CHECK", code],
                "EXPECTED_SCALE_LOSS",
            )
        else:
            expected = "SCAN" if code == "WRONG_BARCODE" else "CALIBRATE-2280-1"
            require(
                not report["scanned"]
                and not camera
                and not report["files"]
                and serial["failed_step"] == expected
                and serial["issues"] == [code]
                and report["issues"] == ["SERIAL_CHECK", "NOT_RECORDED", code],
                "EXPECTED_PRE_SCAN",
            )
        require(
            code in report["issues"] and not report["passed"] and not report["lane"], "UNEXPECTED_BLOCK"
        )
    else:
        require(report["passed"] and report["lane"]["passed"], "RETURN_NOT_VERIFIED")
        proof = report["lane"]["evidence"]
        require(proof["net_g"] == 1800 and proof["receipts"] == 1 and proof["pending"] == 0, "RETURN_COUNT")


def check_demo(home, pin):
    from pilot.rc_log import RECORD, directory, unpack

    doc = verify_run(home, pin)
    require(
        doc["serial_simulated"]
        and doc["camera_simulated"]
        and doc["attempts"] == len(PLAN)
        and doc["verified"] == doc["reviewed"] == 2
        and doc["blocked"] == 4
        and not doc["interrupted"]
        and not doc["hold"]
        and doc["reconnects_total"] >= 2
        and doc["boot"] == 1,
        "DEMO_INCOMPLETE",
    )
    log = ReturnLog(home)
    for (key, entry), (_, params, code) in zip(log.finished.items(), PLAN, strict=True):
        report = unpack(directory(home, key) / "attempt.json", entry["pin"], RECORD)
        check_item(report, params, code)
        require(
            (log.reviews.get(key) or {}).get("disposition") == ("ISOLATED" if entry["review"] else None),
            "DEMO_REVIEW",
        )
    return doc


def rehearse(home):
    from pilot.rc_log import RECORD, directory, unpack

    require(not home.exists(), "NEW_DIRECTORY_REQUIRED")
    with ReturnService(home) as s:
        before = s.wait()
        for lost, restored in [("DISCONNECT", "PORT_SWAP"), ("CAMERA_DISCONNECT", "NORMAL")]:
            s.simulate(lost)
            outage = s.wait(False)
            require(not outage["ready"] and outage["epoch"] != before["epoch"], "NOT_OFFLINE")
            print("设备离线", outage["issues"], "本次未派单", flush=True)
            s.simulate(restored)
            after = s.wait()
            require(after["epoch"] > outage["epoch"] and not after["active"], "RECONNECT")
            print("设备已重新识别，代次", after["epoch"], flush=True)
            before = after
        for name, params, code in PLAN:
            state = s.wait()
            key = uuid4().hex
            print("开始", name, key, flush=True)
            command = dict(boot=state["boot"], epoch=state["epoch"], **params)
            row = s.submit(key, **command)
            entry = s.journal.finished[key]
            report = unpack(directory(home, key) / "attempt.json", entry["pin"], RECORD)
            print(
                "拦截" if code or row["reason"] else "模拟签收",
                report["issues"] or row["receipt"],
                flush=True,
            )
            check_item(report, params, code)
            require(s.submit(key, **command) == row, "REPLAY_MISMATCH")
            if s.status()["hold"]:
                require(code and s.status()["hold"] == key, "UNEXPECTED_HOLD")
                s.acknowledge(key, "ISOLATED")
                print("本次故障样例已模拟隔离，原片及拦截记录保留。", flush=True)
    check_demo(home, s.pin)
    return s.pin

"""H04-H07, H09. Only fixed synthetic fixtures and separately pinned rehearsal reports."""

import json
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from PIL import Image, ImageDraw

from core.common import Problem, require
from templates.appeal import redact
from worker.bundle import verify

DOCS = Path(__file__).resolve().parents[1] / "docs"
FIXTURES = {
    "preview": (
        "evidence30/phase30/preview.png",
        "d8da87c5efe1e8a1eccbbf54945d2bdc9485ba0b66c44e351703229878601367",
    ),
    "package": (
        "evidence30/phase30/internal.zip",
        "1d98dd9105a9de1506e67f7cf14bdafbeab89854b8dde797e7828fa2ab00a464",
    ),
    "key": (
        "evidence30/phase30/export-public-key.hex",
        "4bb927195380ed9527f264a8051cacc507df2491ab056cc16d22e636d62d65ea",
    ),
    "fault": (
        "evidence-p3/runtime.json",
        "80aff589e9f48d68ef5b949eb40f5354e4fe7a0d006918ca48c1499ffdfc55fc",
    ),
    "upgrade": (
        "evidence-p3/upgrade-recovery.json",
        "53fbe355359795b5758c41925358d01db45e043f76f90f0f707c4e047008a214",
    ),
    "rollback": (
        "evidence-p3/upgrade-success.json",
        "520b15992866d09c0370f73eefc6a5d44d4ab896caf8efeada7ef63d4c3c25a7",
    ),
    "restart": (
        "evidence-pilot/restart/first-order.json",
        "bb260bee0bb35b8ae0f56118bd030ab2eac0bbe3139dec11b988f63408e93b87",
    ),
}


def checked(name):
    require(name in FIXTURES, 422, "UNKNOWN_FIXTURE")
    file, expected = FIXTURES[name]
    try:
        data = (DOCS / file).read_bytes()
    except OSError as exc:
        raise Problem(409, "REPORT_MISSING") from exc
    require(sha256(data).hexdigest() == expected, 409, "REPORT_CHANGED")
    return data


def result(ok, summary, metrics, issue):
    return dict(passed=ok, simulated=True, summary=summary, metrics=metrics, issues=[] if ok else [issue])


def score(row):
    return row["topic"] == "WEIGHT" and row["basis"] == "NET" and row["delta"] == 50


def count(rows):
    return dict(
        n=len(rows),
        distinct=len({r["participant"] for r in rows}),
        correct=sum(map(score, rows)),
        gross_errors=sum(r["basis"] == "GROSS" or r["delta"] == 370 for r in rows),
    )


def mask_test(leak):
    # An artificial waybill stripe and a public seal occupy disjoint rectangles.
    src = Image.new("RGB", (256, 160), "white")
    d = ImageDraw.Draw(src)
    d.rectangle((0, 0, 255, 39), fill="red")
    d.rectangle((80, 60, 179, 119), fill="green")
    buf = BytesIO()
    src.save(buf, format="PNG")
    masked = redact(buf.getvalue(), (0, 0, 256, 160) if leak else (80, 60, 180, 120))
    with Image.open(BytesIO(masked)) as im:
        sample = im.crop((0, 0, 256, 40))
        return sample.getcolors() == [(256 * 40, (32, 55, 69))] and im.getpixel((96, 84)) == (0, 128, 0)


def reading(scenario):
    require(scenario in ("NORMAL", "MISREAD", "DUPLICATE", "MASK_LEAK"), 422, "BAD_SCENARIO")
    source = sha256(checked("preview")).hexdigest()
    rows = []
    for n in range(10):
        misread = n >= (8 if scenario == "MISREAD" else 9)
        rows.append(
            dict(
                participant=n + 1 if scenario != "DUPLICATE" or n < 9 else 1,
                delta=370 if misread else 50,
                topic="WEIGHT",
                basis="GROSS" if misread else "NET",
            )
        )
    metrics = dict(
        **count(rows),
        masked=mask_test(scenario == "MASK_LEAK"),
        source=source,
        real_participants=0,
        answers=rows,
    )
    ok = metrics["distinct"] == 10 and metrics["correct"] >= 9 and metrics["masked"]
    return result(ok, "模拟答卷与遮罩检查完成", metrics, "读图复述、样本唯一性或遮罩检查未通过")


def handoff(scenario):
    require(
        scenario in ("NORMAL", "WRONG_HASH", "WRONG_TARGET", "REVOKED", "WRONG_RECEIPT"),
        422,
        "BAD_SCENARIO",
    )
    raw = checked("package")
    key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(checked("key").decode().strip()))
    manifest = verify(raw, key)
    with ZipFile(BytesIO(raw)) as z:
        summary = json.loads(z.read("checks/summary.json"))
        require(
            summary["images"] == "masked" and summary["snapshot"] == manifest["snapshot_id"],
            409,
            "MASK_SCOPE",
        )
    expected = dict(
        recipient="SIM-DESK",
        snapshot=manifest["snapshot_id"],
        files=[dict(name=r["name"], sha256=r["sha256"]) for r in manifest["files"]],
    )
    from pilot.receipt import exercise

    receipt = exercise(expected, scenario)
    return result(
        receipt["passed"],
        "内部包验签与模拟回执核对完成",
        dict(verified_files=len(manifest["files"]), sent=False, external_allowed=False, **receipt),
        "收件范围、附件摘要、授权状态或回执不匹配，已拒绝登记",
    )


def archived(code):
    try:
        if code == "H06":
            d = json.loads(checked("restart"))
            m = d["metrics"]
            ok = (
                d["passed"]
                and d["simulated"]
                and m["old_grant_blocked"]
                and m["freeze_preserved"]
                and m["reclosed"]
                and not m["production_open"]
                and m["simulated_rto_seconds"] > 0
                and m["verified_files"] > 0
            )
            title = "复核隔离恢复与模拟首单"
        elif code == "H07":
            first = json.loads(checked("upgrade"))
            second = json.loads(checked("rollback"))
            m = dict(
                wait=first["wait"]["outcome"],
                failed=first["failed"]["outcome"],
                backlog=first["failed"]["backlog"],
                resumed=first["resumed"],
                new_queue=second["new_queue_resumed"],
            )
            ok = (
                m["wait"] == "WAIT_SEAL"
                and m["failed"] == "ROLLED_BACK"
                and m["resumed"]
                and m["new_queue"]
            )
            title = "复核三期升级、在途任务与回退"
        elif code == "H09":
            d = json.loads(checked("fault"))
            m = d["T18-02"]
            ok = (
                m["retained_manual"]
                and m["zip_reverified"]
                and m["review_writes"] == m["review_events"] == 1
                and d["T18-02-clean"]["workers_stopped"]
            )
            title = "复核三期联合故障与人工补证"
        else:
            raise ValueError("unknown id")
        return result(bool(ok), title, m, "历史记录不满足复核条件")
    except (Problem, OSError, ValueError, TypeError, KeyError):
        return result(False, "未取得匹配的验收记录", {}, "记录缺失、已更改或结构不完整，请复验")

"""Local evidence selection and deterministic checks. Never turn a visual guess into a business decision."""

import hashlib

from core.common import digest, require
from pilot import advice_model as model
from pilot import dossier_book as book
from pilot import dossier_store

KINDS = {
    "evidence/lock.png": "锁重画面",
    "evidence/terminal.png": "采集结束",
    "intake/outside.png": "拆包前外箱",
    "intake/opened.png": "开箱全貌",
    "intake/product.png": "商品实物",
    "intake/inspection.png": "验货局部",
    "intake/packaging.png": "包装物",
    "supplement.png": "售后附图",
}
LABELS = {
    "苹果": "APPLE",
    "梨": "PEAR",
    "橙": "ORANGE",
    "橘": "ORANGE",
    "猕猴桃": "KIWI",
    "葡萄": "GRAPE",
    "柚": "POMELO",
    "桃": "PEACH",
    "芒": "MANGO",
    "薯": "SWEET_POTATO",
    "山药": "YAM",
    "土豆": "POTATO",
    "板栗": "CHESTNUT",
    "榛子": "HAZELNUT",
    "枣": "DATE",
    "核桃": "WALNUT",
    "玉米": "CORN",
    "莲藕": "LOTUS",
}


def available(events, rights):
    options = []
    for event in events:
        if event["action"] not in ("seal", "submit"):
            continue
        supplement = event["action"] == "submit"
        if not supplement and not rights & {"manage", "originals"}:
            continue
        for item in event["body"]["files"]:
            name = item["name"]
            if name not in KINDS:
                continue
            origin = "claim" if supplement else "return" if event["cid"] else "shipping"
            options.append(
                dict(
                    id=f"{event['version']}-{name.rsplit('/', 1)[-1][:-4]}",
                    version=event["version"],
                    label=KINDS[name],
                    origin=origin,
                    name=name,
                    sha256=item["sha256"],
                    at=event["at"],
                )
            )
    return options


def load(c, scope):
    source, oid, cid = scope
    order, events = book.context(c, (source, oid))
    case = next((row for row in order["cases"] if str(row["id"]) == cid), None)
    require(case is not None, 404, "ORDER_CASE_MISSING")
    shared = book.relevant(events, cid)
    info = book.inspect_case(order, case, events)
    other = None
    if source == "SIM":
        other = c.execute(
            """select count(distinct a.oid) from ship_trade.trade_case a
            join ship_trade.trade_order b on b.id=a.oid
            join ship_trade.trade_order t on t.id=%s and t.buyer=b.buyer
            where a.oid<>t.id and a.opened < %s and a.opened >= %s::timestamptz-interval '30 days'""",
            (int(oid), case["opened"], case["opened"]),
        ).fetchone()[0]
    held = any(x["held"] for x in case.get("existing", []))
    locked = held or not order.get("writable", True) or case["state"] == "CANCELLED"
    basis = digest([info["facts"], [e["checksum"] for e in shared], other, len(order["cases"])])
    return dict(
        scope=scope,
        order=order,
        case=case,
        events=shared,
        info=info,
        locked=locked,
        basis=basis,
        other=other,
    )


def measures(context):
    case = context["case"]
    order = context["order"]
    physical = context["info"]["physical"]
    partial = (
        case.get("scenario") in ("PARTIAL", "MIXED") or len(order["lines"]) > 1 or len(order["cases"]) > 1
    )
    sent = order.get("net")
    received = case.get("net") if physical else None
    logs = []
    for cid in ("", str(case["id"])):
        row = book.leg(context["events"], cid)
        logs.append(row["body"]["net_g"] if row and row["action"] == "seal" else None)
    compare = physical and not partial and sent is not None and received is not None
    delta = sent - received if compare else None
    reasons = list(context["info"]["warnings"])
    if partial and physical:
        reasons.append("多件、多笔或部分退回，先按明细核量，停用整单失重提示。")
    if delta is not None and delta < 0:
        reasons.append(f"退回净重多 {-delta} 克，请核实吸水、夹带包装或称量偏差。")
    if delta is not None and delta > 0:
        reasons.append(f"退回净重少 {delta} 克，请复秤并核对时长、温区、包装和冰袋。")
    if compare and not sent:
        reasons.append("发货净重缺少有效的正数记录，请核对原始称量。")
    if case.get("condition") and case["condition"] != "完好":
        reasons.append("收件登记存在异常，请查看拆包及验货画面。")
    if (context["other"] or 0) >= 2:
        reasons.append("近 30 天另有多单申请，请核对同批次质量与物流记录，频次不能作为责任依据。")
    missing = context["info"]["missing"]
    priority = "补充材料" if missing else "重点核对" if reasons else "常规核对"
    return dict(
        sent=sent,
        received=received,
        delta=delta,
        comparable=compare,
        calibrated=False,
        physical=physical,
        captured=logs,
        other=context["other"],
        priority=priority,
        reasons=reasons,
        missing=missing,
    )


def render(c, context, rights, selection):
    options = available(context["events"], rights)
    require(type(selection) is list and 1 <= len(selection) <= 4, 422, "AI_SELECTION")
    pictures = []
    sources = []
    seen = set()
    verified = {}
    for part in selection:
        require(
            isinstance(part, dict)
            and set(part) == {"id", "area"}
            and type(part["id"]) is str
            and part["id"] not in seen,
            422,
            "AI_SELECTION",
        )
        chosen = next((x for x in options if x["id"] == part["id"]), None)
        require(chosen, 403, "AI_IMAGE")
        seen.add(part["id"])
        event = next(e for e in context["events"] if e["version"] == chosen["version"])
        if event["version"] not in verified:
            verified[event["version"]] = dossier_store.checked_files(c, event)
        data = model.jpeg(verified[event["version"]][chosen["name"]], part["area"])
        sources.append(dict(chosen, area=part["area"], sent_hash=hashlib.sha256(data).hexdigest()))
        pictures.append(data)
    require(sum(map(len, pictures)) <= 4194304, 422, "AI_LIMIT")
    return sources, pictures


def findings(context, sources, frames):
    expected = set()
    for line in context["order"]["lines"]:
        for k, v in LABELS.items():
            if k in str(line.get("name", "")):
                expected.add(v)
                break
    warnings = []
    observed = {}
    for src, row in zip(sources, frames, strict=True):
        prefix = f"图 {row['slot']} "
        scan = row.get("scan")
        bar = row.get("barcode")
        text_code = row.get("code") if row["quality"] == "CLEAR" and row["confidence"] == "HIGH" else None
        code = text_code or bar
        if scan in ("MULTIPLE", "UNSUPPORTED"):
            warnings.append(prefix + "包含多个条码或非演练码，请只截取一个演练标签，当前编号无法判定。")
        elif bar and text_code and bar != text_code:
            warnings.append(prefix + "本机条码和云端文字不同，当前编号无法判定，请放大原图核实。")
        elif code:
            expected_code = None
            if code.startswith("SIM-R"):
                expected_code = context["case"].get("tracking")
            elif code.startswith("SIM-S"):
                expected_code = context["order"].get("tracking")
            elif code.startswith(("SHP-", "RET-")):
                event = book.leg(context["events"], "" if code.startswith("SHP-") else context["scope"][2])
                if event and event["action"] == "seal":
                    expected_code = event["body"]["parcel"]
            text = (
                "无可核对的预期编号"
                if not expected_code
                else "与登记号一致"
                if code == expected_code
                else "与登记号不同"
            )
            warnings.append(prefix + text + "，请人工逐位确认。")
        if row["confidence"] != "HIGH" or row["quality"] != "CLEAR":
            if (
                row["quality"] == "CLEAR"
                and row["confidence"] == "MEDIUM"
                and row["mark"] not in ("UNKNOWN", "NORMAL")
            ):
                warnings.append(
                    prefix + "模型标出了疑似异常区域，把握不足。请放大选区，换角度核对光影、果梗和破口。"
                )
            else:
                warnings.append(prefix + "画面或把握不足，请核对原图，必要时补拍。")
            continue
        if row["product"] not in ("UNKNOWN", "MIXED", "OTHER"):
            observed.setdefault(src["origin"], set()).add(row["product"])
        if (
            row["product"] not in ("UNKNOWN", "MIXED", "OTHER")
            and expected
            and row["product"] not in expected
        ):
            warnings.append(prefix + "候选品类和订单描述不同，请核对分箱、批次和实物。")
        if row["defect"] not in ("NONE", "UNKNOWN") or row["mark"] not in ("NORMAL", "UNKNOWN"):
            warnings.append(prefix + "有疑似外观异常，请核实光影并比对发货画面。")
        if row["package"] in ("TORN", "WET"):
            warnings.append(prefix + "有包装破损或浸湿迹象，请核查开箱前外观。")
    if (
        observed.get("shipping")
        and observed.get("return")
        and not observed["shipping"].intersection(observed["return"])
    ):
        warnings.append("发货和退回的候选品类没有重合，请分件核对，排除遮挡和多品混装。")
    return warnings

"""Fixed, localized summary sheet. All captions come from an allowlist or typed values."""

import math
import os
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from edge.tare import mg

INK = "#153344"
TEAL = "#006c60"
SLATE = "#466373"
GOLD = "#a45912"
LABELS = {"ship": "发货称重", "seal": "封箱特写", "return": "退件拆箱"}
TOPICS = {"WEIGHT": "商品重量核对", "SEAL": "封箱状态核对", "COUNT": "商品数量核对"}
NOTES = {
    "WEIGHT": "请对照发货、退件两次净重。",
    "SEAL": "请核对包装及封口状态。",
    "COUNT": "请逐件核对数量与包装范围。",
}
FONT_ROOT = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"


@lru_cache(maxsize=40)
def _font(size, bold):
    path = os.getenv("P1_REPORT_FONT") or str(FONT_ROOT / ("msyhbd.ttc" if bold else "msyh.ttc"))
    return ImageFont.truetype(path, size)


def _arrow(g, box, x, y):
    x0, y0, x1, y1 = box
    endx = x0 + round((x1 - x0) * x / 100)
    endy = y0 + round((y1 - y0) * y / 100)
    ax = endx + (90 if x <= 50 else -90)
    ay = endy + (72 if y <= 50 else -72)
    direction = math.atan2(ay - endy, ax - endx)
    ends = [
        (endx + 28 * math.cos(direction + k), endy + 28 * math.sin(direction + k)) for k in (-0.55, 0.55)
    ]
    for color, width in (("#ffffff", 14), ("#e74426", 8)):
        g.line((ax, ay, endx, endy), fill=color, width=width)
        g.line([ends[0], (endx, endy), ends[1]], fill=color, width=width, joint="curve")


def _gram(value):
    if value is None:
        return "待核对"
    whole, fraction = divmod(abs(value), 1000)
    sign = "-" if value < 0 else ""
    return f"{sign}{whole:,}.{fraction:03d}".rstrip("0").rstrip(".") + " g"


def draw_summary(spec, shots):
    page = Image.new("RGB", (1240, 1754), "#ffffff")
    g = ImageDraw.Draw(page)

    def text(x, y, s, size, color=INK, bold=False, width=1120):
        font = _font(size, bold)
        while size > 16 and g.textlength(s, font=font) > width:
            size -= 1
            font = _font(size, bold)
        g.text((x, y), s, font=font, fill=color, anchor="lm")

    def panel(x, y, idx, title):
        g.rounded_rectangle((x, y, x + 550, y + 412), radius=19, fill="#f2f6f6", outline="#d6e1e2", width=2)
        g.rounded_rectangle((x + 21, y + 13, x + 80, y + 57), radius=9, fill=TEAL)
        text(x + 31, y + 34, idx, 28, "white", True)
        text(x + 100, y + 33, title, 30, bold=True)

    def caption(slot):
        if slot == "return" and refund:
            return "仅退款，退件影像不适用"
        if slot not in shots:
            return "缺少对应录像，待补证"
        _, point = shots[slot]
        ms = point["ms"]
        source = "退件" if slot == "return" else "发货"
        return f"{source}主摄    {ms // 60000:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}    第 {point['frame']} 帧"

    refund = spec["refund_only"]
    # Preserve 1 mg increments without exposing floating point subtraction artifacts.
    ship = mg(spec["ship_g"])
    ret = None if refund else mg(spec["return_g"])
    delta = ship - ret if spec["comparable"] and ship is not None and ret is not None else None
    missing = [k for k in LABELS if k not in shots and not (k == "return" and refund)]
    marked = spec["mark"].lower()
    note = spec["note"]
    g.rectangle((0, 0, 1239, 152), fill=INK)
    g.rectangle((60, 39, 69, 111), fill="#5bd3ad")
    text(96, 73, TOPICS[note], 56, "white", True)
    text(830, 51, "模拟材料    /    脱敏预览", 29, "#a4eedc", True)
    text(830, 104, "材料编号    " + spec["reference"], 25, "white")

    g.rounded_rectangle((60, 183, 1180, 340), radius=18, fill="#e4f4ef")
    text(87, 221, "净重差额    发货减退回", 26, TEAL, True)
    text(85, 280, _gram(delta) if delta is not None else "不作整箱比较", 52, TEAL, True, 465)
    if refund:
        status = "仅退款，无退件称重"
    elif delta is None:
        status = "称量或比较范围待核对"
    elif not delta:
        status = "两次记录的净重一致"
    else:
        status = "退回比发货" + ("少 " if delta > 0 else "多 ") + _gram(abs(delta))
    text(584, 231, status, 34, bold=True, width=565)
    text(
        584,
        290,
        "缺少影像，请先补证" if missing else NOTES[note],
        27,
        GOLD if missing else SLATE,
        width=565,
    )

    places = [(60, 372), (630, 372), (60, 803)]
    for i, (slot, (x, y)) in enumerate(zip(LABELS, places, strict=True), 1):
        panel(x, y, f"{i:02}", LABELS[slot])
        if slot in shots:
            page.paste(shots[slot][0].resize((512, 288), Image.Resampling.LANCZOS), (x + 19, y + 69))
            text(x + 24, y + 382, caption(slot), 24, SLATE, width=508)
        else:
            g.rounded_rectangle((x + 19, y + 69, x + 530, y + 357), radius=10, fill="#e4eceb")
            skip = slot == "return" and refund
            text(x + 45, y + 174, "不适用" if skip else "待补证", 41, SLATE if skip else GOLD, True)
            text(x + 45, y + 245, caption(slot), 28, SLATE)
            text(x + 24, y + 382, "本格不引用其他订单的材料", 23, SLATE)

    x, y = 630, 803
    if marked in shots:
        panel(x, y, "04", "人工标注    /    " + LABELS[marked])
        page.paste(shots[marked][0].resize((512, 288), Image.Resampling.LANCZOS), (x + 19, y + 69))
        _arrow(g, (x + 25, y + 75, x + 524, y + 350), spec["x"], spec["y"])
        text(x + 24, y + 382, caption(marked), 24, SLATE, width=508)
    else:
        panel(x, y, "04", "核对说明")
        text(x + 27, y + 120, "请复核所选画面", 33, TEAL, True)
        text(x + 27, y + 184, "仅退款，核对发货材料。" if refund else NOTES[note], 27, width=494)
        text(x + 27, y + 239, "下方只列已登记的净重。", 27, width=494)
        text(x + 27, y + 294, "差额不能单独判定责任。", 27, width=494)
        text(x + 27, y + 382, "未标注" if marked == "none" else "所选影像缺失，无法标注", 24, SLATE)

    text(61, 1280, "净重记录", 36, bold=True)
    text(836, 1282, "单位   g      /      共用零点", 25, SLATE)
    max_mg = max(1, ship or 0, ret or 0)
    for i, (name, value) in enumerate((("发货", ship), ("退回", ret))):
        center = 1365 + i * 90
        text(62, center, name, 31, bold=True)
        g.rectangle((183, center - 20, 862, center + 20), fill="#ecf1f1")
        if value is not None and delta is not None and value > 0:
            g.rectangle(
                (183, center - 20, 182 + max(1, round(value / max_mg * 680)), center + 20),
                fill=TEAL if not i else "#467393",
            )
        text(898, center, "不适用" if refund and i else _gram(value), 35, INK, True, 275)
    if delta is not None:
        g.line((181, 1329, 181, 1490), fill=INK, width=3)
        text(173, 1515, "0", 23, SLATE)
    else:
        text(182, 1518, "未建立可比口径，保留数值，不绘制对比柱。", 24, SLATE)
    g.line((60, 1565, 1180, 1565), fill="#c8d7d5", width=2)
    mask = "加强遮罩" if spec["mask"] == "STRICT" else "标准遮罩"
    text(60, 1612, f"{mask}    ·    画面时间自原片段首帧起算，标注不改写原件。", 27, TEAL, True)
    text(60, 1677, "请按材料编号、附件清单和签名核验文件，差额仅供复核。", 26, SLATE)
    text(1097, 1677, "1 / 1", 24, SLATE)
    if spec["compact"]:
        return page.resize((992, 1404), Image.Resampling.LANCZOS).quantize(colors=128).convert("RGB")
    return page

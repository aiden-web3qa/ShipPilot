"""Local RC-02 handoff snapshot. Signed source records always take precedence."""

import hashlib
import io
import os
from fractions import Fraction
from html import escape
from pathlib import Path
from uuid import uuid4

import av

from pilot.field_record import require
from pilot.live_log import directory, safe
from pilot.rc_log import RECORD, unpack, verified_state

ADVICE = {
    "SERIAL_CHECK": "检查扫码枪与秤的连接、参考件和称量轨迹。未确认前不要补扫。",
    "SCALE_DISCONNECT": "检查秤的供电和串口。恢复后先回零，再用已知重量复称。",
    "SCALE_DRIFT": "移走包裹并检查秤台。回零后重做中心和偏载校准。",
    "SCALE_TIMEOUT": "检查稳定标志、秤台振动和串口协议。未锁重时禁止估值。",
    "OVERLOAD": "移开超量程物品，核对参考件及秤的量程。",
    "NO_ZERO": "清空秤台并确认回零，检查是否存在挤压或异物。",
    "SCAN_DISCONNECT": "检查扫码枪端口、供电和设备标识。先查看当前试验是否已有扫码记录。",
    "MULTIPLE_SCANS": "本次收到多个扫码结果。隔离相邻退件，核对实物与输入记录。",
    "WRONG_BARCODE": "只允许测试退件 IN-9016。请将发货标签与退货标签分开。",
    "CAMERA_CHECK": "核对俯拍和侧拍的连续性、曝光、供电及带宽。保留失败片段。",
    "CAMERA_DISCONNECT": "核对两路相机连接和画面方向，等待重新识别。",
    "WEIGHT_OUTSIDE_VIDEO": "锁重超出双路录像共同覆盖时段。检查时序和试录时长。",
    "DEVICE_CHANGED": "设备代次已变化。重新确认扫码枪、秤与两路相机，再发起新试验。",
    "WRONG_DEVICE": "设备身份不符。核对设备标识和接线，不得用相邻工位设备替代。",
    "DEVICE_IO": "清点未完成。检查设备驱动、权限和连接。",
    "DISK_LOW": "暂停采集，保留原记录并腾出本机空间。重新检查可用容量。",
    "BIND_FAILED": "查找失败阶段与本地回执，核实是否已封存。不得直接重扫。",
    "INTERRUPTED": "作业意外中断。检查原目录、残留片段及回执，核对实物后再解除暂停。",
    "OPERATOR_CANCELLED": "操作员已取消。核对本次是否生成片段，不复用原编号。",
    "STOP_REQUESTED": "已请求停机。保留现有结果，核对是否完成封存。",
    "CLOCK_REVERSED": "采集时钟发生回退。保留记录并校对主机时钟。",
}


def help_for(issues):
    return next(
        (ADVICE[item] for item in reversed(issues) if item in ADVICE),
        "停止本件试验，记录错误代码、编号和时间，交运维复查。",
    )


def _preview(path, count=None):
    """Build a viewing copy of previously checked original media."""
    result = io.BytesIO()
    with (
        av.open(path if isinstance(path, io.BytesIO) else str(path), mode="r", format="mpegts") as source,
        av.open(result, "w", format="mp4") as dest,
    ):
        source.streams.video[0].cctx.thread_count = 1
        stream = dest.add_stream("libx264", rate=10)
        codec = stream.codec_context
        codec.width, codec.height = 768, 432
        codec.pix_fmt = "yuv420p"
        codec.thread_count = 1
        codec.time_base = Fraction(1, 1000)
        codec.options = {"preset": "veryfast", "crf": "18", "x264-params": "keyint=10:bframes=0:scenecut=0"}
        first = None
        frames = 0
        for frame in source.decode(video=0):
            timestamp = round(frame.pts * frame.time_base * 1000)
            if first is None:
                first = timestamp
            view = frame.reformat(768, 432, format="yuv420p")
            view.pts = timestamp - first
            view.time_base = Fraction(1, 1000)
            for packet in stream.encode(view):
                dest.mux(packet)
            frames += 1
        require(frames > 0 and (count is None or frames == count), "PREVIEW_COUNT")
        for packet in stream.encode(None):
            dest.mux(packet)
    return result.getvalue()


def _panel(home, entry, order, review, previews):
    row = entry["row"]
    key = row["attempt"]
    good = row["state"] == "VERIFIED"
    status = {"BLOCKED": "已拦截", "VERIFIED": "模拟签收", "INTERRUPTED": "中断"}[row["state"]]
    badge = "pass" if good else "warn"
    text = (
        f'<article><header><b>第 {order:02d} 笔</b><span class="{badge}">{status}</span></header>'
        f"<p>试验编号　<code>{key}</code></p>"
    )
    disposition = "已隔离" if review and review["disposition"] == "ISOLATED" else "已核对"
    if entry["review"]:
        text += f'<p class="note">处置登记　{disposition if review else "等待核对，暂停新作业"}</p>'
    if not entry["pin"]:
        return text + "<p>" + ADVICE["INTERRUPTED"] + "</p></article>"
    folder = directory(home, key)
    rep = unpack(folder / "attempt.json", entry["pin"], RECORD)
    path = "../attempts/" + key + "/"
    text += f"<p>{escape(rep['package'])}　·　{escape(rep['light'])}　·　{'已扫码' if rep['scanned'] else '未确认扫码'}</p>"
    if not good:
        text += (
            f"<p>{escape(help_for(rep['issues']))}</p><code>{' · '.join(map(escape, rep['issues']))}</code>"
        )
    else:
        proof = rep["lane"]["evidence"]
        text += f"<h3>净重 {proof['net_g']:,} 克</h3><p>锁重 {proof['locked_g']:,} 克，合计扣重 {proof['tare_g']} 克。退件已模拟收件，验货结果待人工复核。</p>"
        text += f"<p>模拟回执　<code>{escape(row['receipt'])}</code></p><p>收件记录　<code>{escape(proof['intake_id'])}</code></p>"
        text += '<div class="streams">'
        for stream in rep["camera"]["streams"]:
            name = stream["file"]
            require(name in {"top.ts", "side.ts"}, "BAD_ORIGINAL")
            side = "俯拍" if name == "top.ts" else "侧拍"
            text += f"<div><b>{side} · {stream['frames']} 帧</b>"
            if rep["camera_simulated"]:
                target = key + "-" + name[:-3] + ".mp4"
                previews[target] = _preview(folder / "clips" / name, stream["frames"])
                text += f'<video controls preload="metadata" muted playsinline aria-label="{side}模拟回放" src="{target}"></video>'
            text += f"<p>首帧写入 {stream['first_ms']} 毫秒</p>"
            if rep["camera_simulated"]:
                text += f'<a href="{path}clips/{name}" download>保存{side}原片</a></div>'
            else:
                text += f"<code>attempts/{key}/clips/{name}</code></div>"
        text += f'</div><p><a href="{path}evidence/manifest.json">封存清单</a>　<a href="{path}evidence/receipt.json">签收凭证</a>　<a href="{path}evidence/intake.json">收件与验货</a></p>'
    return text + f'<p><a href="{path}attempt.json">本次作业记录</a></p></article>'


def _render(doc, pin, panels):
    capture = "合成扫码、秤和录像" if doc["serial_simulated"] else "本机串口与双路录像"
    outcome = "暂停新单，等待人工核对" if doc["hold"] else "逐笔结果"
    extra = (
        "已核验作业提供低分辨率 MP4 预览，请用原始 TS 文件核对证据。"
        if doc["camera_simulated"]
        else "实际录像仅保留在本机原目录。"
    )
    counts = zip(
        ["作业数", "模拟签收", "已拦截", "中断", "重连成功"],
        ["attempts", "verified", "blocked", "interrupted", "reconnects_total"],
        strict=True,
    )
    stats = "".join(
        f"<div><small>{title}</small><strong>{doc[field]}</strong></div>" for title, field in counts
    )
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none';media-src 'self' file:;style-src 'unsafe-inline';base-uri 'none';form-action 'none'">
<title>RC-02 退货原片与交班记录</title><style>
*{{box-sizing:border-box}}body{{background:#f2f6f6;color:#153638;font:16px/1.66 system-ui,"Microsoft YaHei",sans-serif;max-width:1080px;margin:auto;padding:22px clamp(14px,4%,40px);overflow-wrap:anywhere}}
header,.stats{{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap}}header{{color:#135558;border-bottom:1px solid #d3e2de;padding-bottom:12px;font-weight:650}}
h1{{font-size:clamp(24px,4vw,36px);margin:18px 0 6px}}h2{{font-size:21px;margin:22px 0 12px}}h3{{font-size:19px;margin:12px 0}}p{{margin:8px 0}}
aside,.note{{background:#fff1d9;color:#804314;padding:10px 16px;border-left:4px solid #b6621d;margin:13px 0}}
.stats,article,footer{{background:white;border:1px solid #d3e2de;border-radius:12px;padding:17px 20px;margin:13px 0}}
.stats>div{{min-width:86px}}strong{{display:block;font-size:26px;color:#005e55}}
small{{font-size:14px;color:#486865}}span{{padding:3px 12px;border-radius:7px;font-size:14px}}.pass{{color:#006553;background:#d7f2e9}}.warn{{color:#874200;background:#ffedd0}}
.streams{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;margin:18px 0}}video{{display:block;background:#142725;width:100%;aspect-ratio:16/9;margin:7px 0;border-radius:8px}}code{{font-family:Consolas,monospace;font-size:14px}}
a{{color:#00675d;text-underline-offset:4px}}a:focus-visible{{outline:3px solid #c76200;outline-offset:3px}}
@media(max-width:680px){{.streams{{grid-template-columns:1fr}}article,.stats,footer{{padding:12px}}}}
@media print{{body{{background:white;font-size:10pt;padding:0}}video{{display:none}}article{{break-inside:avoid}}}}
</style></head><body>
<header><b>WH1　/　RC-02 退货工位</b><small>生成于 {escape(doc["generated_at"])} UTC</small></header>
<h1>退货原片与交班记录</h1><p>{capture}　·　测试退件 IN-9016　·　启动 {doc["boot"]} 次</p>
<aside>隔离演练。拆包、保管、收件和验货使用模拟业务，未触发退款，未完成现场签认。</aside>
<div class="stats">{stats}</div>
<h2>{outcome}</h2><p>待核对编号　<code>{doc["hold"] or "无"}</code></p>
<p>{extra} 中断与已隔离记录均保留在计数中。</p>
{panels or "<article>尚未发起试验。</article>"}
<footer>本页是导出时的快照。换人交班须从完整工位目录运行复验，用交班人另存的摘要核对原件与凭证。<p>汇总文件 SHA-256　<code>{pin}</code></p></footer></body></html>"""


def snapshot(home, pin, create=False, *, historical=False):
    """Rebuild the complete view deterministically. Never trust an edited HTML report."""
    home = Path(home)
    doc, finished, reviews = verified_state(home, pin, historical=historical)
    target = safe(home / ("review-" + pin[:16]))
    previews = {}
    panels = []
    for number, (key, entry) in enumerate(finished.items(), 1):
        panels.append(_panel(home, entry, number, reviews.get(key), previews))
    previews["index.html"] = _render(doc, pin, "".join(panels)).encode("utf8")
    if create and not target.exists():
        stage = home / (".preview-" + uuid4().hex)
        stage.mkdir()
        for name, raw in previews.items():
            with (stage / name).open("xb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
        os.rename(stage, target)
    require(target.is_dir() and {p.name for p in target.iterdir()} == set(previews), "REVIEW_FILES")
    for name, raw in previews.items():
        path = safe(target / name)
        require(
            path.is_file() and path.stat().st_size == len(raw) and path.stat().st_nlink == 1, "REVIEW_FILES"
        )
        with path.open("rb") as f:
            require(
                hashlib.file_digest(f, "sha256").digest() == hashlib.sha256(raw).digest(), "REVIEW_CHANGED"
            )
    return target / "index.html"

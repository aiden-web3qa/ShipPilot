"""Isolated ST-03 + RC-02 commissioning drill for ShipPilot 1.1.1."""

import argparse
import csv
import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from uuid import uuid4

import av

from core.common import Problem
from pilot import dr_archive as backup
from pilot import dr_audit as audit
from pilot import dr_runtime as server
from pilot import net_hub as hub
from pilot import net_media as media
from pilot import net_node as nodes
from pilot import net_wire as wire
from pilot.delivery_install import version

SITES = ("ST-03", "RC-02")
ROLES = {"ST-03": "发货", "RC-02": "退货"}
VIEWS = ("top", "side")
STEPS = {
    "ready": "中央服务就绪，两个工位独立登记",
    "protect": "发货相机和退货秤故障分别阻止派单",
    "review": "设备恢复后逐项认领、复核并关闭告警",
    "normal": "两台工位在线办理，签收后复查无重复记录",
    "lease": "领取第二批测试任务，重复派单与跨岗转派被拒绝",
    "outage": "停止中央监听，两台工位离线封存并保留各两条事件",
    "restart": "独立工位进程重启，中央未恢复时补传不成功",
    "sync": "中央恢复，两个工位补传并清空队列",
    "identity": "逐件比对工位、包裹、回执、重量与双路原件",
    "backup": "新建备份，通过解密与独立清单核对",
    "isolated": "恢复到空目录，对账前拒绝启用",
    "restored": "原服务已停，独立核账后复核全部回执和原片",
}


class DrillError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def check(ok, code):
    if not ok:
        raise DrillError(code)


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def listening(home):
    ready = threading.Event()
    stop = threading.Event()
    failures = []

    def serve():
        try:
            server.run(home, stop, ready.set)
        except Exception as e:
            failures.append(e)
            ready.set()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        check(ready.wait(90), "LISTENER_TIMEOUT")
        deadline = time.monotonic() + 60
        while not (server.health(home) or {}).get("ready"):
            if failures:
                raise failures[0]
            check(time.monotonic() < deadline, "NOT_READY")
            time.sleep(0.2)
        yield
    finally:
        stop.set()
        thread.join(55)
        check(not thread.is_alive(), "SHUTDOWN_TIMEOUT")
    if failures:
        raise failures[0]
    check(server.health(home)["state"] == "STOPPED", "STOP_FAILED")


def command(home, op, **fields):
    rev = hub.board(home)["revision"]
    return hub.board(home, "trial-lead", dict(id=uuid4().hex, revision=rev, action=op, **fields))


def denied(code, fn, *a, **kw):
    try:
        fn(*a, **kw)
    except Problem as e:
        if e.code == code:
            return
        raise
    raise DrillError("EXPECTED_" + code)


def dual(fn):
    with ThreadPoolExecutor(max_workers=2) as pool:
        return dict(zip(SITES, pool.map(fn, SITES), strict=True))


def pair(root, home, site):
    invite = root / (site + ".json")
    hub.issue(home, site, invite)
    wire.enroll(root / site, invite)
    return sync(root, site)


def sync(root, site):
    with nodes.station(root / site) as client:
        return client.sync()


def check_recovery(alerts):
    required = {("ST-03", "CAMERA"), ("RC-02", "SCALE")}
    observed = [
        (a["station"], a["code"])
        for a in alerts
        if not a["closed"] and a["cleared"] and not a["claimed"] and a["code"] != "OFFLINE"
    ]
    check(len(observed) == 2 and set(observed) == required, "ALERT_MISSING")


def healthy(home, root, *, after_fault=False):
    dual(lambda site: sync(root, site))
    alerts = hub.board(home)["alerts"]
    if after_fault:
        check_recovery(alerts)
        for site in SITES:
            denied("NET_BLOCKED", command, home, "assign", station=site, parcel="SIM-UNCHECKED-" + site)
    for alert in alerts:
        if alert["closed"]:
            continue
        check(
            alert["station"] in SITES
            and alert["code"] in ("OFFLINE", "SCALE", "CAMERA")
            and alert["cleared"],
            "ALERT_OPEN",
        )
        command(home, "claim", alert=alert["id"])
        command(home, "close", alert=alert["id"], reason="隔离演练，已复查模拟设备和本地待传事件")
    closed = {r["id"]: r for r in hub.board(home)["alerts"]}
    check(all(r["closed"] for r in closed.values()), "UNCLOSED")
    check(
        all(
            a["id"] in closed and closed[a["id"]]["claimed"] == "trial-lead"
            for a in alerts
            if not a["closed"]
        ),
        "UNREVIEWED",
    )


def device(home, root, site, fault):
    with nodes.station(root / site) as client:
        client.device(fault)
        check(client.sync()["health"] == fault, "NO_FAULT")
        denied("NET_BLOCKED", command, home, "assign", station=site, parcel="SIM-FAULT-" + site)
        client.device("OK")
        check(client.sync()["health"] == "OK", "NO_REPAIR")


def dispatch(home, root, site, parcel):
    sync(root, site)
    command(home, "assign", station=site, parcel=parcel)
    target = next(j for j in hub.board(home)["jobs"] if j["parcel"] == parcel)
    other = next(s for s in SITES if s != site)
    denied(
        "NET_CONFLICT", command, home, "transfer", station=other, job=target["id"], reason="演练跨岗误转"
    )
    denied("NET_CONFLICT", command, home, "assign", station=other, parcel=parcel)
    view = sync(root, site)
    check(view["job"]["parcel"] == parcel and view["job"]["stage"] == "LEASED", "BAD_LEASE")


def seal(root, site, parcel, offline):
    start = time.perf_counter()
    with nodes.station(root / site) as client:
        check(client.status()["job"]["parcel"] == parcel, "WRONG_PARCEL")
        check(client.act("start")["pending"] == 1, "BAD_START")
        if not offline:
            client.sync()
        state = client.act("finish")
        check(state["pending"] == (2 if offline else 1), "BAD_SEAL")
        if offline:
            denied("NET_OFFLINE", client.sync)
        return dict(
            parcel=parcel,
            station=site,
            pending=state["pending"],
            mode="offline" if offline else "online",
            seal_ms=round((time.perf_counter() - start) * 1000),
        )


def restart_offline(root, site):
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "pilot.net_node", "once", "--home", str(root / site)],
        capture_output=True,
        timeout=80,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    row = json.loads(proc.stdout)
    check(
        proc.returncode == 2
        and row["error"] == "NET_OFFLINE"
        and row["pending"] == 2
        and row["station"] == site,
        "OFFLINE_RESTART",
    )
    return row["pending"]


def upload(root, site):
    start = time.perf_counter()
    with nodes.station(root / site) as client:
        view = client.sync()
        check(
            view["station"] == site
            and view["pending"] == 0
            and not view["error"]
            and not view["job"]
            and not view["blocked"],
            "NOT_DRAINED",
        )
        ack = view["last_receipt"]
        check(ack and client.sync()["last_receipt"] == ack, "ACK_CHANGED")
    return dict(receipt=ack, upload_ms=round((time.perf_counter() - start) * 1000), remaining=0)


def check_title(title, row, view):
    parts = title.split(" ")
    check(
        len(parts) == 6
        and parts[:3] == ["SIM", row["station"], row["parcel"]]
        and parts[-1] == view
        and wire.hexkey(parts[3], 32)
        and parts[4].isascii()
        and parts[4].isdecimal()
        and 0 < len(parts[4]) <= 12
        and str(int(parts[4])) == parts[4]
        and int(parts[4]) > 0,
        "VIDEO_REFERENCE",
    )
    return parts[3], int(parts[4])


def video(path, row, view):
    with av.open(io.BytesIO(path.read_bytes()), "r", format="mp4") as stream:
        title = stream.metadata.get("title", "")
        source = check_title(title, row, view)
        count = sum(1 for _ in stream.decode(video=0))
        check(count == 30, "FRAME_COUNT")
        return source


def reconcile(home, rows, out=None):
    tickets = {r["receipt"] for r in rows}
    check(len(rows) == len(tickets) == len({r["parcel"] for r in rows}) == 4, "COUNT")
    with hub.transaction(home) as c:
        jobs = c.execute("select parcel,receipt,stage from net_job").fetchall()
        check(
            len(jobs) == 4
            and all(j["stage"] == "DONE" for j in jobs)
            and {j["receipt"] for j in jobs} == tickets,
            "CENTRAL_DIFFERENCE",
        )
        check(
            c.execute("select count(*) from net_upload where op in ('start','finish')").fetchone()[0] == 8,
            "EVENT_COUNT",
        )
        for r in rows:
            proof = hub.verify(c, r["receipt"])
            check(
                proof["parcel"] == r["parcel"]
                and proof["station"] == r["station"]
                and proof["verified"]
                and proof["simulated"]
                and not proof["production_open"]
                and proof["weight_g"] == 1800
                and proof["frames"] == 60,
                "WRONG_BINDING",
            )
            if out is not None:
                folder = out / r["parcel"]
                media.export(c, proof, folder)
                for view in VIEWS:
                    f = folder / (view + ".mp4")
                    check(digest(f) == proof["media"][view]["sha256"], "CLIP_DIFFERENCE")
                    event = c.execute(
                        "select job, at from net_upload where receipt=?", (r["receipt"],)
                    ).fetchone()
                    check(video(f, r, view) == (event["job"], event["at"]), "VIDEO_EVENT")
                r.update(media=proof["media"], weight_g=proof["weight_g"], sample=proof["sha256"])
            else:
                check(r["media"] == proof["media"] and r["sample"] == proof["sha256"], "RESTORE_MISMATCH")


def drill(root, out, doc):
    def mark(code):
        check(code == list(STEPS)[len(doc["steps"])], "STEP_ORDER")
        doc["steps"].append(dict(code=code, at=stamp()))
        print(code, STEPS[code], flush=True)

    home = root / "central"
    vault = root / "backups"
    key = root / "secret"
    base = hub.initialize(home, port=port())
    backup.configure(home, vault, key)
    jobs = doc["jobs"]
    with listening(home):
        lanes = [pair(root, home, s) for s in SITES]
        check(len({x["device"] for x in lanes}) == 2, "DUPLICATE_DEVICE")
        mark("ready")
        device(home, root, "ST-03", "CAMERA")
        device(home, root, "RC-02", "SCALE")
        mark("protect")
        healthy(home, root, after_fault=True)
        mark("review")
        for i, mode in enumerate(("ON", "OFF")):
            parcels = {s: "SIM-" + mode + "-" + s + "-" + doc["batch"] for s in SITES}
            for site in SITES:
                dispatch(home, root, site, parcels[site])
            if i:
                mark("lease")
                break
            batch = dual(lambda s, refs=parcels: seal(root, s, refs[s], False))
            for site, info in dual(lambda s: upload(root, s)).items():
                jobs.append({**batch[site], **info})
            healthy(home, root)
            mark("normal")
    down = time.monotonic()
    batch = dual(lambda s: seal(root, s, parcels[s], True))
    mark("outage")
    doc["pending_after_restart"] = dual(lambda s: restart_offline(root, s))
    mark("restart")
    with listening(home):
        doc["offline_ms"] = round((time.monotonic() - down) * 1000)
        for site, info in dual(lambda s: upload(root, s)).items():
            jobs.append({**batch[site], **info})
        healthy(home, root)
        mark("sync")
        reconcile(home, jobs, out)
        mark("identity")
        snapshot = backup.backup(home)
        check(snapshot["receipts"] == 4 and not snapshot["pending"], "SNAPSHOT_COUNTS")
        ref = root / "reference.json"
        inventory = audit.inventory(home, ref)
    point = vault / snapshot["archive"]
    verified = backup.verify(point, key)
    check(verified["verified"] and inventory["receipts"] == 4, "BACKUP_FAILED")
    mark("backup")
    started = time.monotonic()
    recovered = root / "empty"
    marker = backup.restore(point, key, recovered, port=port())
    check(marker["isolated"] and marker["fingerprint"] != base["fingerprint"], "RECOVERY_NOT_ISOLATED")
    denied("DR_ISOLATED", server.preflight, recovered)

    def activate():
        return backup.activate(
            recovered,
            point.name,
            "test-supervisor",
            "模拟主机已停，独立清单及两台工位均已核账",
            source_offline=True,
            reconciled=True,
        )

    denied("DR_COMPARE_REQUIRED", activate)
    mark("isolated")
    same = audit.compare(recovered, ref, inventory["sha256"])
    check(same["matched"] and same["ledger"] and same["same_source"], "INVENTORY")
    check(activate()["activated"], "ISOLATION")
    reconcile(recovered, jobs)
    doc["recovery_ms"] = round((time.monotonic() - started) * 1000)
    mark("restored")


def expected(doc):
    return [
        ("online" if m == "ON" else "offline", s, "SIM-" + m + "-" + s + "-" + doc["batch"])
        for m in ("ON", "OFF")
        for s in SITES
    ]


def verify_document(doc):
    check(
        doc["version"] == "1.1.1"
        and doc["format"] == "WH1-pair/1"
        and doc["simulated"] is True
        and doc["production_open"] is False
        and doc["field_signed"] is False
        and doc["physical_devices"] == 0,
        "SCOPE",
    )
    check(len(doc["batch"]) == 8 and all(c in "0123456789ABCDEF" for c in doc["batch"]), "BATCH")
    check(doc["pending_after_restart"] == dict.fromkeys(SITES, 2), "PERSISTENCE")
    check([x["code"] for x in doc["steps"]] == list(STEPS), "STEPS")
    times = [datetime.fromisoformat(x["at"]) for x in doc["steps"]]
    check(all(x.tzinfo is not None for x in times) and times == sorted(times), "TIME")
    check(len(doc["jobs"]) == 4 and len({r["receipt"] for r in doc["jobs"]}) == 4, "DUPLICATE")
    check([(r["mode"], r["station"], r["parcel"]) for r in doc["jobs"]] == expected(doc), "PARCEL")
    for r in doc["jobs"]:
        check(
            r["weight_g"] == 1800
            and r["remaining"] == 0
            and r["pending"] == (2 if r["mode"] == "offline" else 1),
            "QUEUE",
        )
        check(wire.hexkey(r["receipt"], 32) and wire.hexkey(r["sample"], 64), "TICKET")
        check(set(r["media"]) == set(VIEWS) and len({r["media"][k]["sha256"] for k in VIEWS}) == 2, "VIEW")
        for view in VIEWS:
            clip = r["media"][view]
            check(wire.hexkey(clip["sha256"], 64) and 0 < clip["bytes"] <= media.LIMIT, "CLIP")
        for value in [r["seal_ms"], r["upload_ms"], doc["offline_ms"], doc["recovery_ms"]]:
            check(type(value) is int and value >= 0, "DURATION")


def render(doc):
    verify_document(doc)
    cards = []
    for r in doc["jobs"]:
        links = "".join(
            f'<a href="{r["parcel"]}/{view}.mp4">查看{label}录像</a>'
            for view, label in [("top", "俯拍"), ("side", "侧拍")]
        )
        cards.append(f"""<article><div class="row"><b>{r["station"]}　{ROLES[r["station"]]}</b><span>{"断网后补传" if r["mode"] == "offline" else "在线签收"}</span></div>
        <h3>{r["parcel"]}</h3><p>模拟重量 {r["weight_g"]} 克 · 待传 {r["remaining"]} 条 · 两路各 30 帧</p>
        <p>回执 <code>{r["receipt"]}</code></p><p>封存阶段 {r["seal_ms"]} 毫秒　同步复核 {r["upload_ms"]} 毫秒</p>
        <div class="links">{links}</div></article>""")
    timeline = "".join(
        f"<li><small>{escape(x['at'][11:23])} UTC</small> {STEPS[x['code']]}</li>" for x in doc["steps"]
    )
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none';style-src 'unsafe-inline';base-uri 'none';form-action 'none'">
<title>双工位模拟验收 · WH1</title><style>
*{{box-sizing:border-box}}body{{max-width:1100px;margin:auto;color:#153943;background:#f3f7f6;padding:26px 4%;font:16px/1.65 system-ui,"Microsoft YaHei",sans-serif;overflow-wrap:anywhere}}
header,.row,.links{{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:6px}}
header{{color:#07675c;border-bottom:1px solid #c9d9d6;padding-bottom:12px;font-weight:bold}}
h1{{font-size:clamp(24px,4vw,34px);margin:16px 0 6px}}h2{{font-size:20px;margin-bottom:10px}}h3{{font-size:17px;margin:10px 0}}p{{margin:6px 0 10px}}
section,article{{background:white;border:1px solid #d0dfda;border-radius:12px;padding:17px;min-width:0}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,340px),1fr));gap:13px}}
strong,span{{color:#056458}}.links{{justify-content:flex-start}}a{{color:#005f5b;padding:6px 10px;background:#e4f4ee;border-radius:6px}}
small{{font-variant-numeric:tabular-nums;color:#516b70;display:inline-block;min-width:144px}}
aside{{border-left:4px solid #af6416;padding:10px 15px;background:#fff2dc;color:#65360b}}
li{{padding:4px 0}}code{{font-size:14px}}ol{{margin:0;padding-left:24px}}
@media print{{.links{{display:none}}article,li{{break-inside:avoid}}body{{padding:0;background:white;font-size:11pt}}}}
</style><header>发货留证　/　WH1　1.1.1 <b>批次　{doc["batch"]}</b></header>
<h1>双工位断网与恢复演练</h1>
<aside>本机模拟 · 未接入真实外设 · 未现场签认 · 禁止用于真实交付</aside>
<p>开始时间　{escape(doc["steps"][0]["at"])}　共 <strong>4 件模拟包裹、8 段录像、4 份回执</strong>。重启时两台工位各保留 2 条事件，补传后全部清零。恢复副本逐笔复核通过。</p>
<h2>逐单核对</h2><div class="grid">{"".join(cards)}</div>
<h2>演练记录</h2><section><ol>{timeline}</ol></section>
<h2>结果适用范围</h2><p>从监听停止到重新就绪 {doc["offline_ms"]} 毫秒，从开始恢复到复核旧回执 {doc["recovery_ms"]} 毫秒。后者仅为同机恢复演练耗时，未覆盖异机部署、授权和恢复后首次业务签收。视频为合成 MP4，播放失败可从对应包裹目录用本地播放器打开。</p>
<p>报告是生成时的快照，复核前请用独立保存的摘要运行核验工具。包裹与岗位联调库中的业务样例分别编号。</p></html>"""


def table(doc):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(
        [
            "批次",
            "工位",
            "方式",
            "包裹编号",
            "模拟克重",
            "封存待传",
            "同步后待传",
            "签收回执",
            "俯拍SHA256",
            "侧拍SHA256",
            "来源",
        ]
    )
    for r in doc["jobs"]:
        writer.writerow(
            [
                doc["batch"],
                r["station"],
                r["mode"],
                r["parcel"],
                r["weight_g"],
                r["pending"],
                r["remaining"],
                r["receipt"],
                r["media"]["top"]["sha256"],
                r["media"]["side"]["sha256"],
                "模拟未签认",
            ]
        )
    return stream.getvalue().encode("utf-8-sig")


def files(doc):
    return ["report.json", "index.html", "receipts.csv"] + [
        r["parcel"] + "/" + view + ".mp4" for r in doc["jobs"] for view in VIEWS
    ]


def verify(out, pin):
    check(wire.hexkey(pin, 64), "CHECKSUM")
    check(out.is_dir() and not out.is_symlink() and not out.is_junction(), "FOLDER")
    index = out / "manifest.json"
    check(
        index.is_file()
        and not index.is_symlink()
        and index.stat().st_size <= 16384
        and digest(index) == pin,
        "MANIFEST",
    )
    hashes = json.loads(index.read_bytes())
    report = out / "report.json"
    check(
        not report.is_symlink()
        and report.stat().st_size <= 65536
        and digest(report) == hashes["report.json"],
        "REPORT",
    )
    doc = json.loads(report.read_bytes())
    verify_document(doc)
    wanted = files(doc)
    check(set(hashes) == set(wanted), "INVENTORY")
    check({p.name for p in out.iterdir()} == {x.split("/")[0] for x in wanted} | {"manifest.json"}, "EXTRA")
    for r in doc["jobs"]:
        directory = out / r["parcel"]
        check(
            not directory.is_junction()
            and not directory.is_symlink()
            and {p.name for p in directory.iterdir()} == {"top.mp4", "side.mp4"},
            "MEDIA_DIRECTORY",
        )
    for name in wanted:
        path = out / name
        check(
            path.is_file()
            and not path.is_symlink()
            and path.stat().st_size < 2**20
            and digest(path) == hashes[name],
            "FILE_HASH",
        )
    check(
        (out / "index.html").read_bytes() == render(doc).encode("utf8")
        and (out / "receipts.csv").read_bytes() == table(doc),
        "RENDER",
    )
    seen = set()
    for r in doc["jobs"]:
        identities = set()
        for view in VIEWS:
            path = out / r["parcel"] / (view + ".mp4")
            check(
                path.stat().st_size == r["media"][view]["bytes"]
                and digest(path) == r["media"][view]["sha256"],
                "SOURCE_DIFFERENCE",
            )
            identities.add(video(path, r, view))
        check(len(identities) == 1, "VIDEO_MISMATCH")
        seen.add(next(iter(identities))[0])
    check(len(seen) == 4, "VIDEO_REUSE")
    return doc


def report_directory(path):
    # Normalize parent segments lexically before opening anything. Never follow a junction.
    # On Windows abspath can remove a trailing dot before the check.
    if any(p not in {".", ".."} and p.endswith((" ", ".")) for p in path.parts):
        raise Problem(422, "NET_DIRECTORY")
    return wire.private_path(Path(os.path.normpath(path.absolute())))


def run(out):
    out = report_directory(out)
    out.mkdir(parents=True, exist_ok=False)
    doc = dict(
        format="WH1-pair/1",
        version="1.1.1",
        batch=uuid4().hex[:8].upper(),
        simulated=True,
        physical_devices=0,
        field_signed=False,
        production_open=False,
        jobs=[],
        steps=[],
    )
    try:
        with tempfile.TemporaryDirectory(prefix="wh1-pair-") as work:
            drill(Path(work).resolve(), out, doc)
        verify_document(doc)
        (out / "index.html").write_bytes(render(doc).encode("utf8"))
        (out / "receipts.csv").write_bytes(table(doc))
        (out / "report.json").write_text(json.dumps(doc, indent=2, ensure_ascii=False), "utf8")
        index = out / "manifest.json"
        index.write_text(json.dumps({p: digest(out / p) for p in files(doc)}, indent=2), "utf8")
        pin = digest(index)
        verify(out, pin)
        print("核验通过。请另存清单摘要", pin, flush=True)
        return pin
    except Exception as exc:
        (out / "INCOMPLETE.txt").write_text(
            "未完成演练。请另选新目录重试。已完成步骤 "
            + str(len(doc["steps"]))
            + "。错误类别 "
            + type(exc).__name__,
            "utf8",
        )
        raise


def entry(value):
    return value.strip().lstrip(chr(65279)).strip().strip(chr(34))


def main():
    p = argparse.ArgumentParser(description="WH1 双工位隔离模拟。仅使用临时目录和回环 HTTPS。")
    p.add_argument("mode", choices=["run", "verify"])
    p.add_argument("directory", type=Path, nargs="?")
    p.add_argument("--pin", help="独立保存的 manifest.json SHA-256")
    args = p.parse_args()
    if args.mode == "verify" and not args.directory:
        try:
            raw = entry(input("请输入报告目录，或将报告文件夹拖到此窗口并回车　"))
            if not raw:
                raise EOFError
            args.directory = Path(raw)
            args.pin = entry(input("请输入独立保存的 64 位摘要　"))
        except (EOFError, KeyboardInterrupt):
            print("未指定报告或摘要，已退出核验。", file=sys.stderr)
            return 2
    if (args.mode == "verify") != bool(args.pin):
        p.error("核验必须提供独立摘要，执行演练无需提供。")
    try:
        if args.mode == "run":
            check(version()["current"] == "1.1.1", "VERSION")
            folder = args.directory or Path(__file__).resolve().parent / "records" / (
                datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid4().hex[:8]
            )
            folder = report_directory(folder)
            print("本次仅用临时中央库及合成工位，结果目录", folder, flush=True)
            run(folder)
        else:
            verify(report_directory(args.directory), args.pin.strip().lower())
            print("复验通过。四笔模拟回执、八段录像与独立摘要一致。")
        return 0
    except FileExistsError:
        print("输出目录已存在。为保护旧记录，请使用新目录。", file=sys.stderr)
        return 2
    except Exception as exc:
        details = {
            "NET_DIRECTORY": "请使用本机普通目录，避开网络共享、目录联接和符号链接。",
            "FOLDER": "请拖入含 manifest.json 的报告文件夹，并确认路径可读。",
            "MANIFEST": "报告清单缺失或摘要与独立留存值不同，请核对批次。",
            "CHECKSUM": "请输入另存的 64 位十六进制清单摘要。",
            "EXTRA": "报告目录有多余或遗漏文件，请核对原件。",
            "FILE_HASH": "报告文件已变化，请核对原件并暂停交接。",
        }
        code = getattr(exc, "code", type(exc).__name__)
        if not isinstance(code, str) or not code.replace("_", "").isalnum() or len(code) > 48:
            code = type(exc).__name__
        print(
            "未通过。",
            details.get(code, "请核查安装版本、目录权限、磁盘空间与报告完整性。"),
            code,
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())

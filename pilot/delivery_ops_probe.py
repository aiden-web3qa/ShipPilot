"""Queries use static paths and read-only database handles. Never start a service or repair a queue."""

import json
import shutil
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import UTC, datetime

from pilot import delivery_ops_field as field
from pilot import persist_archive as ar

FORMAT = "ship-diagnostics/1"


def _read(file, limit):
    p = field.path(file)
    field.ensure(p.is_file() and 0 < p.stat().st_size <= limit)
    return p.read_bytes()


class SnapshotChanged(RuntimeError):
    """A sidecar appeared or the database changed during an immutable read."""


def _stat(p):
    if p.exists():
        s = p.stat()
        return s.st_ino, s.st_mtime_ns, s.st_size
    return None


@contextmanager
def _readonly(file):
    # An inactive WAL database opened in the default read-only mode can still
    # create -shm/-wal files. Avoid opening it in that mode without its sidecars.
    db = field.path(file)
    field.ensure(db.is_file() and db.stat().st_size > 0)
    wal, shm, journal = [field.path(db.with_name(db.name + s)) for s in ("-wal", "-shm", "-journal")]
    before = (_stat(db), _stat(wal), _stat(journal))
    live = wal.is_file() and shm.is_file()
    if not live:
        if before[1] or before[2]:
            raise SnapshotChanged
    with closing(
        sqlite3.connect(db.as_uri() + "?mode=ro" + ("" if live else "&immutable=1"), uri=True, timeout=1)
    ) as con:
        con.execute("pragma trusted_schema=off")
        con.execute("pragma query_only=on")
        con.execute("begin")
        yield con
    if not live and before != (_stat(db), _stat(wal), _stat(journal)):
        raise SnapshotChanged


def _sample(fn, root, add):
    # A WAL may open between the immutable read and its final stat check.
    # Never publish partial rows or retry integrity/permission errors.
    for attempt in range(4):
        rows: list[tuple[str, str, str, str]] = []
        try:
            fn(root, lambda *values, batch=rows: batch.append(values))
        except (SnapshotChanged, sqlite3.OperationalError) as exc:
            if isinstance(exc, sqlite3.OperationalError) and (
                getattr(exc, "sqlite_errorcode", 0) & 255
            ) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            if attempt == 3:
                raise SnapshotChanged from exc
            time.sleep(0.05 * (attempt + 1))
        else:
            for row in rows:
                add(*row)
            return


def _business(root, add):
    from pilot import persist_identity
    from pilot.persist_pg_schema import VERSION

    field.ensure(not field.path(root / "ISOLATED").exists())
    key = _read(root / "storage.key", 32)
    field.ensure(len(key) == 32)
    ctl = json.loads(ar.unseal(key, "control-v1", _read(root / "storage.bin", 64 * 1024 * 1024)))
    ver = ctl["version"]
    field.ensure(ctl["format"] == 1 and type(ver) is int and 0 < ver <= VERSION)
    if not ctl["active"]:
        add("store", "业务目录", "WARN", "已建立控制记录，尚无活动数据代。请完成首次部署")
        return
    generation = root / "generations" / ar.valid_id(ctl["active"])
    pg = generation / "pg"
    marker = json.loads(_read(pg / "cluster.json", 16384))
    actual = _read(pg / "data" / "PG_VERSION", 16).decode("ascii").strip()
    field.ensure(actual.isdecimal() and marker["major"] == actual and marker["system_identifier"])
    with _readonly(root / "accounts.sqlite3") as c:
        field.ensure(persist_identity._catalog(c) == persist_identity._reference(persist_identity.VERSION))
        field.ensure(
            c.execute("select install, version from storage_format").fetchall()
            == [(ctl["install"], persist_identity.VERSION)]
        )
    with _readonly(generation / "business" / "station.sqlite3") as c:
        field.ensure(
            c.execute("select 1 from sqlite_schema where type='table' and name='local_session'").fetchone()
        )
        c.execute("select tenant, station, evidence_id, state from local_session limit 0")
    add(
        "store",
        "业务目录",
        "WARN" if ver < VERSION else "PASS",
        f"控制记录、账号库归属、工位表及数据库版本标识已核对。结构版本 {ver}，目标 {VERSION}。未启动 PostgreSQL",
    )
    normal = ctl["clean"] and not ctl["pending"]
    add(
        "store-state",
        "业务切换",
        "PASS" if normal else "WARN",
        "上次正常关闭，无待处理恢复"
        if normal
        else "可能正在运行、异常退出或有恢复申请。先核查恢复记录和进程",
    )
    backups = len(ctl["backups"])
    when = ctl["last_auto"]
    recent = when and 0 <= (datetime.now(UTC) - datetime.fromisoformat(when)).total_seconds() < 900
    state = "FAIL" if ctl["last_error"] else ("PASS" if recent and backups else "WARN")
    add(
        "store-backup",
        "业务备份",
        state,
        f"记录 {backups} 份。"
        + (
            "15 分钟内有自动备份，请另做恢复演练"
            if state == "PASS"
            else "请在备份与恢复中检查最近一次自动备份和存储空间"
        ),
    )


def _hub(root, add):
    from pilot import dr_archive, dr_cert, net_hub, net_store, net_wire

    field.ensure(not field.path(root / "rotate.pending").exists())
    profile = net_hub.profile(root)
    with _readonly(root / net_hub.DB) as c:
        dr_archive.guard(root, c)
        field.ensure(
            c.execute("select version,fingerprint from hub_meta").fetchall()
            == [(net_wire.VERSION, profile["fingerprint"])]
        )
        pending = c.execute("select coalesce(sum(pending),0) from net_lane").fetchone()[0]
        work = c.execute("select count(*) from net_job where " + net_store.ACTIVE).fetchone()[0]
        alerts = c.execute("select count(*) from net_alert where closed=0").fetchone()[0]
        field.ensure(type(pending) is int and pending >= 0)
        add(
            "hub-work",
            "中央队列",
            "WARN" if pending or work or alerts else "PASS",
            f"待传 {pending}，在途 {work}，未结告警 {alerts}。维护前先与各工位对账",
        )
        _, profiles, _key = dr_cert._current(root, c)
        cert = dr_cert._summary(profiles)
    status = "FAIL" if not cert["valid"] else ("WARN" if cert["warning"] else "PASS")
    add(
        "hub-cert",
        "中央证书",
        status,
        f"剩余整天数 {cert['days']}。"
        + ("请核对系统时间并安排停机轮换" if status != "PASS" else "证书、私钥和轮换历史匹配"),
    )


def _hub_backup(root, add):
    from pilot import dr_archive

    status = dr_archive.witness(root)
    now = int(time.time())
    if (
        status["failures"]
        or status["last_success"] > now
        or (status["last_success"] and status["next_due"] + 60 < now)
    ):
        result = "FAIL"
    elif status["warnings"] or not status["last_success"]:
        result = "WARN"
    else:
        result = "PASS"
    add(
        "hub-backup",
        "中央备份",
        result,
        f"成功 {status['sequence']} 次，连续失败 {status['failures']} 次。"
        + ("索引与清单一致，需另做解密核验" if result == "PASS" else "检查首份备份、密钥、清单和剩余空间"),
    )


def _runtime(root, add):
    from pilot import dr_runtime

    row = dr_runtime.health(root)
    if not row:
        add("hub-runtime", "中央运行状态", "WARN", "未配置常驻巡检，请检查备份配置")
        return
    state = row["state"]
    field.ensure(state in dr_runtime.CODES)
    add(
        "hub-runtime",
        "中央运行状态",
        "PASS" if row["ready"] else ("WARN" if state == "STOPPED" else "FAIL"),
        state + ("。心跳有效" if row["ready"] else "。检查进程、时间和备份状态，确认就绪后再派单"),
    )


def _service(root, add):
    from pilot.dr_service import manage

    row = manage("status", root)
    if not row["installed"]:
        add("hub-scm", "Windows 服务", "WARN", "未注册，前台演练可忽略。现场需核对自启动和故障恢复策略")
        return
    valid = row["startup"] == "automatic" and row["recovery_ok"] and row["service_sid"]
    add(
        "hub-scm",
        "Windows 服务",
        ("PASS" if row["state"] == "running" else "WARN") if valid else "FAIL",
        ("已注册，正在运行" if row["state"] == "running" else "已注册，未运行")
        + ("。自启和恢复策略匹配" if valid else "。请核对服务身份、自启和恢复策略"),
    )


def _node(root, add):
    from pilot import net_store, net_wire

    pair = net_wire.identity(root)
    key = _read(root / "node.key", 32)
    field.ensure(len(key) == 32)
    with _readonly(root / "node.sqlite3") as c:
        payload = c.execute("select payload from node where id=1").fetchone()[0]
        state = json.loads(ar.unseal(key, "node/1/state", payload))
        field.ensure(all(state[k] == v for k, v in pair.items()))
        queue = state["queue"]
        journal = c.execute("select id from journal where ack is null").fetchall()
        field.ensure(isinstance(queue, list) and sorted(queue) == sorted(k for (k,) in journal))
    count = len(queue)
    busy = state["job"] is not None
    add(
        "node-queue",
        "工位队列",
        "WARN" if count or busy or state["flight"] else "PASS",
        f"待传 {count}，在途 {int(busy)}，传输未确认 {int(bool(state['flight']))}。切换前确认已补传",
    )
    live = state["running"] and 0 <= time.time() - state["last"] < net_store.TIMEOUT
    reason = "检测到心跳" if live else "无近期心跳，请检查工位进程及网络"
    level = "PASS" if live else "WARN"
    if state["health"] != "OK":
        reason = "设备异常，请检查相机、秤、扫码枪和磁盘"
        level = "FAIL"
    if state["blocked"] or state["error"]:
        reason = "同步中断，保留队列并核查配对、网络、时钟与证书"
        level = "FAIL"
    add("node-health", "工位运行状态", level, reason)


def _pair(hub, node, add):
    from pilot import net_hub, net_wire

    cfg = net_hub.profile(hub)
    access = net_wire.load(node / "access.json")
    pair = net_wire.identity(node)
    field.ensure(all(cfg[k] == access[k] for k in ("version", "warehouse", "host", "port", "fingerprint")))
    with _readonly(hub / net_hub.DB) as c:
        row = c.execute("select device,secret from hub_bind where station=?", (pair["station"],)).fetchone()
        field.ensure(row == (pair["device"], net_hub.fingerprint(access["token"])))
    add("binding", "工位绑定", "PASS", "当前设备凭据与中央登记及证书指纹匹配")


PROBES = {
    "business": [
        (_business, "业务目录", "核查隔离状态、控制密钥、数据代、账号库归属、工位表、数据库版本及文件占用")
    ],
    "hub": [
        (_hub, "中央库与证书", "检查数据库、证书链、隔离标记或中断的轮换"),
        (_hub_backup, "中央备份", "核查备份配置、密钥、索引和清单"),
        (_runtime, "中央运行状态", "检查巡检进程及备份状态"),
        (_service, "Windows 服务", "检查服务查询权限、安装路径及服务身份"),
    ],
    "node": [(_node, "工位队列", "检查工位身份、日志密钥与队列文件，不要清空未传材料")],
}


def _sheet(report):
    return field._csv(
        [["检查时间UTC", "项目编号", "检查项", "状态", "说明"]]
        + [[report["at"], r["id"], r["label"], r["status"], r["detail"]] for r in report["checks"]]
    )


def _bundle(report):
    return {"diagnostics.json": ar.encode(report), "diagnostics.csv": _sheet(report)}


def _okay(checks):
    return any(c["status"] == "PASS" for c in checks) and not any(c["status"] == "FAIL" for c in checks)


@field.public
def diagnose(*, business=None, hub=None, node=None, out=None):
    checks = []

    def add(code, label, status, detail):
        checks.append(dict(id=code, label=label, status=status, detail=detail))

    roots = {}
    field.ensure(any((business, hub, node)), "请至少选择一个待诊断目录")
    for name, value, label in [
        ("business", business, "业务目录"),
        ("hub", hub, "中央目录"),
        ("node", node, "工位目录"),
    ]:
        if not value:
            add(name, label, "SKIP", "未指定目录")
            continue
        try:
            root = field.path(value)
            field.ensure(root.is_dir())
            available = shutil.disk_usage(root).free // (1024 * 1024)
        except Exception:
            add(name, label, "FAIL", "目录不可用。检查本机绝对路径、目录类型和权限")
            continue
        roots[name] = root
        add(
            name,
            label,
            "PASS" if available >= 32 else "FAIL",
            f"卷剩余 {available} MiB。容量还需按现场录像和备份规模核算",
        )
        for fn, subject, advice in PROBES[name]:
            try:
                _sample(fn, root, add)
            except SnapshotChanged:
                add(
                    name + "-" + fn.__name__.strip("_"),
                    subject,
                    "FAIL",
                    "数据库持续变化或日志文件未就绪。待写入结束后重试，勿删除日志文件",
                )
            except Exception:
                add(name + "-" + fn.__name__.strip("_"), subject, "FAIL", advice)
    if "hub" in roots and "node" in roots:
        try:
            _pair(roots["hub"], roots["node"], add)
        except Exception:
            add("binding", "工位绑定", "FAIL", "核对工位登记、中央地址、证书指纹和设备撤销情况")
    report = dict(
        format=FORMAT,
        ok=_okay(checks),
        at=field.stamp(),
        production_open=False,
        field_signed=False,
        checks=checks,
    )
    if out is not None:
        target = field.path(out).resolve()
        field.ensure(
            not any(target.is_relative_to(folder.resolve()) for folder in roots.values()),
            "诊断包请保存到业务、工位和中央目录之外",
        )
        report["package_sha256"] = field.write_zip(out, _bundle(report))
    return report


@field.public
def verify(file, expect):
    files = field.read_zip(file, expect)
    if "diagnostics.json" not in files:
        return field.verify_field(files)
    data = json.loads(files["diagnostics.json"])
    field.ensure(set(data) == {"format", "at", "ok", "checks", "field_signed", "production_open"})
    field.ensure(data["format"] == FORMAT and data["production_open"] is data["field_signed"] is False)
    field.ensure(datetime.fromisoformat(data["at"]).tzinfo is not None)
    checks = data["checks"]
    field.ensure(isinstance(checks, list))
    seen = set()
    for row in checks:
        field.ensure(set(row) == {"id", "label", "status", "detail"})
        key = field.text(row["id"])
        field.ensure(key == row["id"] and key not in seen)
        seen.add(key)
        field.ensure(
            row["status"] in {"PASS", "FAIL", "WARN"} or (row["status"] == "SKIP" and key in PROBES)
        )
        field.text(row["label"])
        field.text(row["detail"])
    field.ensure(PROBES.keys() <= seen and any(row["status"] != "SKIP" for row in checks))
    for row in checks:
        if row["status"] == "PASS" and row["id"] in PROBES:
            required = {
                "business": {"store"},
                "hub": {"hub-work", "hub-cert", "hub-backup", "hub-runtime", "hub-scm"},
                "node": {"node-health", "node-queue"},
            }
            if data["ok"]:
                field.ensure(required[row["id"]] <= seen)
    field.ensure(data["ok"] is _okay(data["checks"]) and files == _bundle(data))
    return dict(kind="diagnostics", ok=data["ok"], production_open=False, field_signed=False)

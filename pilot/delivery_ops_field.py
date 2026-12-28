"""Local, two-person field ledger. No entry grants permission to open production."""

import csv
import hashlib
import io
import json
import os
import re
import secrets
import tempfile
import unicodedata
import zipfile
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from uuid import uuid4

from pilot import persist_archive as ar

FORMAT = "ship-field/1"
LIMIT = 64 * 1024 * 1024
MAX_REPORT = 16 * 1024 * 1024
CASES = (
    ("DP01", "安装环境", "核对系统、架构、空间、写权限、依赖和设备清单，记录不满足条件时的阻止结果"),
    ("DP02", "独立安装", "在干净离线主机安装，核对安装包来源和摘要，验证二次启动与业务数据保留"),
    ("DP03", "首次部署", "按岗位完成向导，检查业务数据、备份和密钥位置，并验证首个主管账号的权限"),
    ("DP04", "升级回退", "保留升级前快照，验证忙碌阻止、成功切换、启动故障回退及待传队列续传"),
    ("DP05", "运维诊断", "注入一项故障，核验原因提示、脱敏诊断包及修复后的复查结果"),
    ("DP06", "验收交接", "核验原件、演练与实测标识、复核人分离、验收导出和独立摘要比对"),
    ("DR01", "目标机环境", "固定安装路径和解释器可读、服务目录最小授权，密钥单独保管"),
    ("DR02", "服务注册", "核实账户、服务 SID、自动启动和故障恢复策略，检查不会接管同名服务"),
    ("DR03", "无人登录开机", "重启目标 Windows 主机，未登录时从另一台工位验心跳、领取、补传与签收"),
    ("DR04", "崩溃恢复", "专用测试机模拟异常退出，记录 5、30、120 秒策略实际延迟和停止重试"),
    ("DR05", "正常维护", "禁用后保持停止，启用后恢复，核实卸载保留数据"),
    ("DR06", "跨机网络", "实测仓库网段、防火墙、工位隔离、断网重连与备用台"),
    ("DR07", "真实设备", "核对相机、秤和扫码枪的原始来源，合成录像不得填为实测"),
    ("DR08", "自动备份", "校验正常峰值下备份频率、耗时、空间、失败重试和保留数量"),
    ("DR09", "独立保管", "分别保管备份、密钥和核对清单，异机解密核验，损坏副本不得启用"),
    ("DR10", "失机恢复", "禁用原机，记录中断和可恢复点，核对丢失或未上传的任务号"),
    ("DR11", "撤销冻结", "逐笔复核旧票据、设备撤销、冻结记录和未结任务，确认原设备无权接单"),
    ("DR12", "恢复时长", "计时到授权主管完成首笔签收与新旧录像核验，另列目标批准依据"),
    ("DR13", "换证与中断", "停机切换并更新各工位，拒绝旧指纹，核对遗留待传、证书历史及中断恢复"),
    ("DR14", "连续值守", "在目标环境连续运行至少24小时，记录内存、磁盘、丢帧、告警和队列峰值"),
    ("DR15", "交付签认", "核查备用机、回退演练、保留与销毁策略、责任人和生产授权"),
)
END = "DR15"


class Invalid(ValueError):
    """Only fixed, non-sensitive messages may cross the diagnostic boundary."""


def ensure(ok, message="验收记录格式有误，请核对文件完整性"):
    if not ok:
        raise Invalid(message)


def public(fn):
    @wraps(fn)
    def call(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Invalid:
            raise
        except Exception:
            raise Invalid("读取或写入失败，请确认文件、权限、占用情况和校验结果") from None

    return call


def path(value):
    from pilot.net_wire import private_path

    try:
        dest = private_path(Path(value))
        ensure(not any(p.is_reserved() for p in (dest, *dest.parents)))
        return dest
    except Exception:
        raise Invalid("请选择本机绝对路径，请勿使用链接、保留名称或共享目录") from None


def stamp():
    return datetime.now(UTC).isoformat(timespec="microseconds")


def text(value, length=500, *, required=True):
    ensure(isinstance(value, str) and value.isprintable(), "文字需单行填写，不可含控制字符")
    value = value.strip()
    ensure(len(value) <= length and (not required or value), f"请填写必填字段，每项最多 {length} 字")
    return value


def _person(value):
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def digest(data):
    return hashlib.sha256(data).hexdigest()


def _evidence(file):
    p = path(file)
    ensure(p.is_file() and 0 < p.stat().st_size <= LIMIT, "证据必须是非空普通文件，最大 64 MiB")
    before = p.stat()
    checksum = ar.hashfile(p)
    after = p.stat()
    ensure(
        (before.st_size, before.st_mtime_ns, before.st_ino)
        == (after.st_size, after.st_mtime_ns, after.st_ino),
        "取证期间文件已变化",
    )
    return checksum


def _matches(row):
    if not row["evidence"]:
        return None
    try:
        return _evidence(row["evidence"]) == row["sha256"]
    except Exception:
        return False


def _meta(site, simulated):
    ensure(type(simulated) is bool, "请明确选择现场或模拟演练")
    return dict(
        format=FORMAT, id=uuid4().hex, site=text(site, 60), simulated=simulated, created=stamp(), history=[]
    )


def _empty(key, title, criterion):
    return dict(
        id=key,
        title=title,
        criterion=criterion,
        status="PENDING",
        operator="",
        reviewer="",
        passed=None,
        observation="",
        shift="",
        device="",
        target="",
        remedy="",
        evidence="",
        sha256="",
        note="",
        recorded="",
        reviewed="",
        revision=0,
    )


def _event(case, operator, observation, passed, shift, device, target, remedy, evidence, sha256):
    ensure(type(passed) is bool, "请选择通过或失败")
    ensure(isinstance(sha256, str) and re.fullmatch("[a-f0-9]{64}", sha256))
    return dict(
        case=case,
        operator=text(operator, 60),
        observation=text(observation),
        passed=passed,
        shift=text(shift),
        device=text(device),
        target=text(target),
        remedy=text(remedy, required=not passed),
        evidence=evidence,
        sha256=sha256,
    )


def _check_reviewer(row, reviewer, approved, note):
    ensure(row["status"] == "REVIEW", "只有待复核的记录可复核")
    who = text(reviewer, 60)
    ensure(_person(who) != _person(row["operator"]), "复核人必须与经办人不同")
    ensure(type(approved) is bool, "请明确选择认可或退回")
    return dict(case=row["id"], reviewer=who, approved=approved, note=text(note))


def _replay(data):
    rows = {k: _empty(k, t, c) for k, t, c in CASES}
    for index, e in enumerate(data["history"], 1):
        k = e["case"]
        row = rows[k]
        when = e["at"]
        ensure(datetime.fromisoformat(when).tzinfo is not None)
        if "operator" in e:
            payload = _event(
                k,
                *(
                    e[a]
                    for a in (
                        "operator",
                        "observation",
                        "passed",
                        "shift",
                        "device",
                        "target",
                        "remedy",
                        "evidence",
                        "sha256",
                    )
                ),
            )
            ensure(e == {**payload, "at": when})
            if k == END:
                ensure(
                    all(r["status"] == "PASS" for a, r in rows.items() if a != END),
                    "请先完成其余各项并复核通过",
                )
            else:
                # A later measurement invalidates the prior handover, including a pending decision.
                rows[END] = _empty(*CASES[-1])
            row.update({a: v for a, v in payload.items() if a != "case"})
            row.update(status="REVIEW", reviewer="", note="", recorded=when, reviewed="", revision=index)
        else:
            payload = _check_reviewer(row, e["reviewer"], e["approved"], e["note"])
            ensure(e == {**payload, "at": when})
            row.update(
                status=("PASS" if row["passed"] else "FAIL") if payload["approved"] else "REJECT",
                reviewer=e["reviewer"],
                note=e["note"],
                reviewed=when,
                revision=index,
            )
    return rows


def _summary(data, verify_files=True):
    rows = _replay(data)
    cache = {}
    for row in rows.values():
        pair = (row["evidence"], row["sha256"])
        if pair not in cache:
            cache[pair] = _matches(row) if verify_files else (True if row["sha256"] else None)
        row["intact"] = cache[pair]
        row["ledger"] = data["id"]
    done = all(r["status"] == "PASS" and r["intact"] for r in rows.values())
    return dict(
        site=data["site"],
        simulated=data["simulated"],
        ready=done and not data["simulated"],
        production_open=False,
        field_signed=False,
        complete=done,
        revision=len(data["history"]),
        cases=list(rows.values()),
    )


@contextmanager
def _session(home, *, editing=None):
    from pilot.persist_service import locked

    folder = path(home)
    keyfile = path(folder / "review.key")
    state = path(folder / "review.seal")
    lock = path(folder / "identity.lock")
    ensure(
        keyfile.is_file()
        and keyfile.stat().st_size == 32
        and state.is_file()
        and 28 < state.stat().st_size <= MAX_REPORT + 28
        and lock.is_file(),
        "找不到完整的验收记录",
    )
    with locked(folder):
        key = keyfile.read_bytes()
        data = ar.read(state, key, FORMAT)
        ensure(data["format"] == FORMAT and type(data["simulated"]) is bool)
        if editing is None:
            view = _summary(data)
        else:
            # Only the selected row feeds the optimistic concurrency check. _commit
            # verifies every current original once before publishing the result.
            view = _summary(data, False)
            row = _current(view, editing, None)
            row["intact"] = _matches(row)
        yield data, view, state, key


@public
def field_init(home, *, simulated=True, site="WH1"):
    folder = path(home)
    data = _meta(site, simulated)
    ensure(not folder.exists() and folder.parent.is_dir(), "请在已有目录中指定一个新验收目录")
    with tempfile.TemporaryDirectory(dir=folder.parent, prefix=".wh1-review-") as work:
        stage = Path(work) / "record"
        stage.mkdir()
        key = secrets.token_bytes(32)
        ar.atomic(stage / "review.key", key)
        ar.store(stage / "review.seal", key, FORMAT, data)
        (stage / "identity.lock").touch(exist_ok=False)
        stage.rename(folder)
    return _summary(data)


@public
def field_status(home):
    with _session(home) as (_, view, *_rest):
        return view


def _current(view, case, expected):
    row = next((r for r in view["cases"] if r["id"] == case), None)
    ensure(row, "验收编号无效")
    ensure(expected is None or expected == row, "记录或证据已更新，请刷新后再操作")
    return row


def _commit(state, key, data, event):
    data["history"].append(dict(**event, at=stamp()))
    ensure(len(ar.encode(data)) <= MAX_REPORT, "记录已满，请保留原目录并另建验收批次")
    view = _summary(data)
    ensure(
        not any(
            r["intact"] is False and (r["id"] == event["case"] or event["case"] == END)
            for r in view["cases"]
        )
        or event.get("approved") is False,
        "证据原件缺失或已变化，请核对原件后重新录入",
    )
    ar.store(state, key, FORMAT, data)
    return view


@public
def record(
    home, case, *, operator, evidence, observation, passed, shift, device, target, remedy="", expected=None
):
    with _session(home, editing=case) as (data, view, state, key):
        _current(view, case, expected)
        p = path(evidence)
        ensure(not p.resolve().is_relative_to(Path(home).resolve()), "证据请单独保管在验收目录之外")
        event = _event(
            case, operator, observation, passed, shift, device, target, remedy, str(p), _evidence(p)
        )
        return _commit(state, key, data, event)


@public
def review(home, case, *, reviewer, approved, note, expected=None):
    with _session(home, editing=case) as (data, view, state, key):
        row = _current(view, case, expected)
        event = _check_reviewer(row, reviewer, approved, note)
        return _commit(state, key, data, event)


def _csv_text(value):
    # Excel also recognizes full-width formula prefixes in some locales.
    raw = str(value)
    v = unicodedata.normalize("NFKC", raw).lstrip()
    return "'" + raw if v.startswith(("=", "@", "+", "-")) else raw


def _csv(rows):
    data = io.StringIO(newline="")
    writer = csv.writer(data)
    for row in rows:
        writer.writerow([_csv_text(x) for x in row])
    return data.getvalue().encode("utf-8-sig")


def _sheet(view):
    titles = {"PENDING": "待录入", "REVIEW": "待复核", "PASS": "通过", "FAIL": "失败", "REJECT": "退回"}
    scope = "模拟演练" if view["simulated"] else "现场记录"
    fields = [
        "id",
        "title",
        "criterion",
        "shift",
        "device",
        "target",
        "observation",
        "sha256",
        "remedy",
        "operator",
        "recorded",
        "reviewer",
        "reviewed",
        "note",
    ]
    return _csv(
        [
            [
                "范围",
                "场地",
                "编号",
                "场景",
                "验收条件",
                "时间与班次",
                "设备和版本",
                "批准目标",
                "实测记录",
                "证据SHA256",
                "异常处理",
                "经办人",
                "录入UTC",
                "复核人",
                "复核UTC",
                "复核意见",
                "经办结果",
                "复核状态",
                "签认",
            ]
        ]
        + [
            [
                scope,
                view["site"],
                *(r[k] for k in fields),
                {None: "", True: "通过", False: "失败"}[r["passed"]],
                titles[r["status"]],
                "未签认",
            ]
            for r in view["cases"]
        ]
    )


def _pack(data):
    share = {**data, "history": [{k: v for k, v in e.items() if k != "evidence"} for e in data["history"]]}
    summary = _summary(data, False)
    result = {k: summary[k] for k in ("complete", "ready", "field_signed", "production_open", "revision")}
    return {
        "history.json": ar.encode(share),
        "review.csv": _sheet(summary),
        "result.json": ar.encode(result),
    }


def _manifest(files):
    return ar.encode({k: digest(value) for k, value in files.items()})


def write_zip(out, files):
    target = path(out)
    ensure(
        target.suffix.lower() == ".zip" and target.parent.is_dir() and not target.exists(),
        "请选择一个新的 .zip 文件",
    )
    tmp = target.parent / ("." + uuid4().hex + ".part")
    with tmp.open("xb") as raw:
        try:
            with zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as zipped:
                for name, blob in files.items():
                    zipped.writestr(name, blob)
                zipped.writestr("checksums.json", _manifest(files))
            raw.flush()
            os.fsync(raw.fileno())
        except Exception:
            raw.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        # Rename never overwrites on Windows. Use a no-replace hard link on POSIX.
        if os.name == "nt":
            tmp.rename(target)
        else:
            os.link(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return ar.hashfile(target)


@public
def export(home, out):
    with _session(home) as (data, view, _, _key):
        ensure(
            not any(row["intact"] is False for row in view["cases"]), "当前证据原件缺失或已变化，请重新登记"
        )
        ensure(not path(out).resolve().is_relative_to(Path(home).resolve()), "验收包请保存在记录目录之外")
        view["package_sha256"] = write_zip(out, _pack(data))
        return view


def read_zip(file, expect):
    src = path(file)
    ensure(src.is_file() and 0 < src.stat().st_size <= 2 * MAX_REPORT, "验收包大小有误")
    before = ar.hashfile(src)
    ensure(
        isinstance(expect, str) and secrets.compare_digest(expect.strip().lower(), before),
        "包摘要与独立保管的记录不符",
    )
    with zipfile.ZipFile(src) as z:
        items = z.infolist()
        names = {i.filename for i in items}
        ensure(
            names
            in [
                {"history.json", "review.csv", "result.json", "checksums.json"},
                {"diagnostics.json", "diagnostics.csv", "checksums.json"},
            ]
            and len(items) == len(names)
        )
        ensure(all(i.file_size <= MAX_REPORT for i in items))
        files = {i.filename: z.read(i) for i in items}
    manifest = files.pop("checksums.json")
    ensure(manifest == _manifest(files) and ar.hashfile(src) == before)
    return files


def verify_field(files):
    share = json.loads(files["history.json"])
    ensure(share["format"] == FORMAT and type(share["simulated"]) is bool)
    ensure(text(share["site"], 60) == share["site"] and re.fullmatch("[0-9a-f]{32}", share["id"]))
    ensure(datetime.fromisoformat(share["created"]).tzinfo is not None)
    data = {**share, "history": [{**e, "evidence": ""} if "operator" in e else e for e in share["history"]]}
    ensure(files == _pack(data))
    return dict(kind="field", simulated=share["simulated"], **json.loads(files["result.json"]))

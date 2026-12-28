"""Per-user offline product slots. The signed release never owns the live databases."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import ExitStack, closing, contextmanager
from hashlib import file_digest
from pathlib import Path
from uuid import uuid4

from pilot import net_wire as wire
from pilot import persist_archive as archive
from pilot.persist_service import locked

BASE = Path(__file__).absolute().parents[1]
FORMAT = "WH1-queue-1"
VERSION = re.compile(r"(?:0|[1-9]\d{0,3})(?:\.(?:0|[1-9]\d{0,3})){2}", re.ASCII)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def local():
    return wire.private_path(Path(os.environ["LOCALAPPDATA"]))


def settings():
    return wire.private_path(local() / "ShipPilotDeploy")


def stores():
    return {"business": local() / "ShipPilot", "hub": settings() / "Hub", "node": settings() / "Station"}


def layout():
    return BASE.parent.parent if BASE.parent.name == "releases" else None


def number(label):
    require(type(label) is str and VERSION.fullmatch(label), "版本编号无效。")
    return tuple(map(int, label.split(".")))


def channel(root):
    path = wire.private_path(root / "channel.json")
    if not path.exists():
        return None
    data = json.loads(path.read_bytes())
    require(
        set(data) == {"current", "previous", "maximum", "format", "point"} and data["format"] == FORMAT,
        "安装记录损坏或队列格式不匹配。",
    )
    current = number(data["current"])
    previous = number(data["previous"]) if data["previous"] else ()
    require(previous < current <= number(data["maximum"]), "版本顺序有误。")
    return data


def version():
    root = layout()
    if root is None:
        return dict(current="源码", previous="", root=str(BASE))
    state = channel(root)
    require(state and state["current"] == BASE.name, "安装版本已变更，请关闭本窗口并重新打开。")
    return dict(current=state["current"], previous=state["previous"], root=str(root))


@contextmanager
def changing():
    root = settings()
    root.mkdir(exist_ok=True, parents=True)
    wire.private_path(root / "identity.lock")
    try:
        with locked(root):
            yield
    except RuntimeError as exc:
        raise ValueError("正在部署或切换版本，请稍后重试。") from exc


def digest(path):
    with path.open("rb") as f:
        return file_digest(f, "sha256").hexdigest()


def _collect(home):
    out = []

    def fail(exc):
        raise exc

    for parent, dirs, files in os.walk(home, onerror=fail):
        directories = set(dirs)
        for name in dirs + files:
            p = Path(parent) / name
            stat = p.lstat()
            require(
                not stat.st_file_attributes & 0x400 and (name in directories or stat.st_nlink == 1),
                "数据目录包含链接，停止升级。",
            )
            if name not in directories and p != home / "identity.lock":
                require(name != "postmaster.pid", "数据库仍在使用或上次没有正常关闭。")
                out.append((p, stat.st_size))
    return sorted(out)


def _idle(kind, home):
    if kind == "business":
        if not (home / "storage.bin").exists():
            require(
                not any(p.name != "identity.lock" for p in home.iterdir()), "业务库缺少控制记录，请先恢复。"
            )
            return 0
        state = archive.read(home / "storage.bin", (home / "storage.key").read_bytes(), "control-v1")
        from pilot import persist_pg

        require(
            state["clean"]
            and not state["pending"]
            and state["version"] <= persist_pg.VERSION
            and not (home / "ISOLATED").exists(),
            "工作台未正常退出、版本不兼容或有待处理恢复，请先核对。",
        )
        if state["active"]:
            archive.valid_id(state["active"])
            db = wire.private_path(home / "generations" / state["active"] / "business/station.sqlite3")
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
                require(
                    not conn.execute(
                        "select 1 from local_session where state in ('STARTING','RECORDING','CLOSING')"
                    ).fetchone(),
                    "请先完成录像封存。",
                )
    if kind == "hub":
        from pilot import dr_runtime
        from pilot.dr_service import manage

        dr_runtime.preflight(home)
        require(
            not manage("status", home)["installed"],
            "中央机已注册常驻服务，请先停用并卸载服务注册，切换后再重新注册。",
        )
    if kind == "node":
        wire.identity(home)
        db = home / "node.sqlite3"
        if not db.exists():
            require(not (home / "node.key").exists(), "工位队列不完整。")
            return 0
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            raw = conn.execute("select payload from node where id=1").fetchone()[0]
            state = json.loads(archive.unseal((home / "node.key").read_bytes(), "node/1/state", raw))
            require(
                not state["running"] and (state["job"] or {}).get("stage") not in {"CAPTURING", "HOLD"},
                "工位录像未封存或有中断，请先处理。",
            )
            pending = [row[0] for row in conn.execute("select id from journal where ack is null")]
            require(sorted(state["queue"]) == sorted(pending), "工位队列不一致。")
            return len(pending)
    return 0


def snapshot(held):
    """Offline recovery point, private to this Windows account. Never used to rewind a queue."""
    selected = {}
    files: list[tuple[str, Path, int]] = []
    pending = 0
    for kind, home in stores().items():
        if wire.private_path(home).exists():
            wire.private_path(home / "identity.lock")
            try:
                held.enter_context(locked(home))
            except RuntimeError as exc:
                raise ValueError("工作台、工位或中央服务正在使用数据，请正常退出后再试。") from exc
            _collect(home)
            pending += _idle(kind, home)
            selected[kind] = home
            files.extend((kind, p, size) for p, size in _collect(home))
    if not files:
        return ""
    base = wire.private_path(settings() / "Points")
    base.mkdir(exist_ok=True)
    require(
        shutil.disk_usage(base).free > sum(n for _, _, n in files) + 512 * 1024**2,
        "磁盘不足以创建升级前快照。",
    )
    tag = uuid4().hex
    with tempfile.TemporaryDirectory(dir=base, prefix=".work-") as work:
        point = Path(work) / tag
        index = {}
        for kind, src, _ in files:
            key = kind + "/" + src.relative_to(selected[kind]).as_posix()
            dst = point / key
            dst.parent.mkdir(parents=True, exist_ok=True)
            before = digest(src)
            shutil.copyfile(src, dst)
            require(before == digest(dst) == digest(src), "快照复核失败。")
            index[key] = before
        current = [
            kind + "/" + p.relative_to(home).as_posix()
            for kind, home in selected.items()
            for p, _ in _collect(home)
        ]
        require(sorted(index) == sorted(current), "快照期间数据发生变化。")
        archive.atomic(
            point / "inventory.json", archive.encode(dict(files=index, pending=pending, format=FORMAT))
        )
        point.rename(base / tag)
    return tag


def _verify(root, target):
    number(target)
    exe = wire.private_path(root / "ShipPilot.exe")
    result = subprocess.run(
        [str(exe), "--verify", target], timeout=300, creationflags=subprocess.CREATE_NO_WINDOW
    )
    require(result.returncode == 0, "版本签名、程序文件或运行时校验失败。")
    version_dir = root / "releases" / target
    require(
        (version_dir / "release.lst").read_text("utf8").splitlines()[0] == target + " " + FORMAT,
        "队列格式不兼容。",
    )
    return version_dir


def smoke(folder):
    for module, arg in (("pilot.delivery_wizard", "--self-test"), ("pilot", "--smoke")):
        result = subprocess.run(
            [str(folder / "runtime/python.exe"), "-E", "-s", "-B", "-X", "utf8", "-m", module, arg],
            cwd=folder,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=200,
        )
        require(result.returncode == 0, "候选版本试启动失败，保留原版本。")


def activate(root, target, reverse=False):
    with changing(), ExitStack() as held:
        state = channel(root)
        number(target)
        if reverse:
            require(state and state["previous"] == target, "没有可以回退的版本。")
        elif state and target == state["current"]:
            _verify(root, target)
            return state
        elif state:
            require(
                number(target) > number(state["current"]) and number(target) >= number(state["maximum"]),
                "拒绝旧安装包，请在运维中心回退。",
            )
        folder = _verify(root, target)
        point = snapshot(held)
        smoke(folder)
        data = dict(
            current=target,
            previous=state["current"] if state and not reverse else "",
            maximum=state["maximum"] if reverse else target,
            format=FORMAT,
            point=point,
        )
        archive.atomic(root / "channel.json", archive.encode(data))
        return data


def rollback():
    current = version()
    require(current["previous"], "没有可以回退的版本。")
    try:
        activate(Path(current["root"]), current["previous"], True)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("回退前核对失败，请检查签名、数据完整性、服务状态和磁盘余量。") from exc


def main():
    try:
        root = layout()
        require(root is not None and len(sys.argv) == 2, "请用安装程序运行。")
        if sys.argv[1] == "install":
            activate(root, BASE.name)
        elif sys.argv[1] == "rollback":
            rollback()
        else:
            return 2
        return 0
    except Exception as exc:
        if type(exc) is ValueError and str(exc).endswith("。"):
            print(str(exc), file=sys.stderr)
        else:
            print("请检查磁盘、权限、服务状态和数据完整性。", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

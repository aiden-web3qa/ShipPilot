"""First-run deployment for a Windows account. WH1 uses synthetic hardware only."""

import argparse
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from hashlib import sha256
from pathlib import Path

from pilot import dr_archive, dr_runtime, net_hub, net_wire, persist_archive
from pilot.delivery_install import (
    BASE,
    changing,
    local,
    require,
    settings,
    stores,
    version,
)
from pilot.delivery_install import rollback as rollback

ROLES = ("desk", "hub", "node")


def _profile_path():
    return net_wire.private_path(settings() / "profile.json")


def _staging():
    return net_wire.private_path(settings() / ".provision-hub")


def _matching_role(role):
    saved = profile()
    if saved:
        return saved["role"] == role
    hubs = (
        stores()["hub"],
        _staging(),
        settings() / "Escrow.key",
        settings() / "Copies",
        settings() / "Ledger",
    )
    # If profile publication failed, never present a different role as a fresh setup.
    hub = any(net_wire.private_path(p).exists() for p in hubs)
    node = net_wire.private_path(stores()["node"]).exists()
    return (not hub or role == "hub") and (not node or role == "node")


def pending_setup():
    """Only public routing hints for the first-run screen. Never expose credentials."""
    if profile() or _matching_role("desk"):
        return {}
    try:
        if _matching_role("hub"):
            home = stores()["hub"]
            cfg = net_hub.profile(home if home.exists() else net_wire.private_path(_staging() / "Hub"))
            return dict(role="hub", host=cfg["host"], port=str(cfg["port"]))
        if _matching_role("node"):
            node = stores()["node"]
            if net_wire.private_path(node / "access.json").exists():
                saved = _node_check("")
                return dict(role="node", station=saved["station"], bound=True)
            return dict(role="node", bound=False)
    except Exception as exc:
        raise ValueError("部署资料不完整，请核查原目录和备份，勿重新初始化。") from exc
    raise ValueError("检测到多种部署资料。请核查原机用途和数据目录。")


def profile():
    try:
        p = _profile_path()
        if not p.exists():
            return None
        data = json.loads(p.read_bytes())
        require(
            set(data) == {"role", "host", "port", "format"}
            and data["role"] in ROLES
            and type(data["format"]) is int
            and data["format"] == 1,
            "部署记录无效。",
        )
        role = data["role"]
        if role != "desk":
            net_wire.address(data["host"], data["port"])
        else:
            require(
                data["host"] == "" and type(data["port"]) is int and data["port"] == 0, "部署记录无效。"
            )
        view = version()
        paths = stores()
        return dict(
            role=role,
            host=data["host"],
            port=data["port"],
            version=view["current"],
            root=view["root"],
            business=str(paths["business"]) if role != "node" else "",
            hub=str(paths["hub"]) if role == "hub" else "",
            node=str(paths["node"]) if role == "node" else "",
        )
    except Exception as exc:
        raise ValueError("无法读取本机部署记录，请检查版本及配置文件，勿重复初始化。") from exc


def _paths():
    for folder in [local(), settings(), *stores().values()]:
        net_wire.private_path(folder)
        require(
            not folder.is_relative_to(BASE) and not BASE.is_relative_to(folder)
            if folder != local()
            else True,
            "数据目录和程序目录需要分开。",
        )
        if folder.exists():
            require(folder.is_dir(), "目录不可用。")
            with tempfile.TemporaryFile(dir=folder) as f:
                f.write(b"WH1")
                f.flush()
                os.fsync(f.fileno())


def _listen(host, port):
    net_wire.address(host, port)
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        s.bind((host, port))


def _check_listener(host, port):
    cfg = profile()
    if cfg and (cfg["role"], cfg["host"], cfg["port"]) != ("hub", host, port):
        return False
    home = stores()["hub"]
    if not home.exists() and _staging().exists():
        home = _staging() / "Hub"
    if cfg or home.exists():
        endpoint = net_hub.profile(home)
        if endpoint["host"] != host or endpoint["port"] != port:
            return False
        if (dr_runtime.health(home) or {}).get("ready"):
            with socket.create_connection((host, port), timeout=2):
                return True
    _listen(host, port)
    return True


def _invitation(bundle):
    doc = net_wire.load(net_wire.private_path(Path(bundle)))
    net_wire.endpoint(doc)
    require(
        set(doc)
        == {
            "version",
            "warehouse",
            "host",
            "port",
            "certificate",
            "fingerprint",
            "station",
            "expires",
            "ticket",
        }
        and doc["station"] in net_wire.STATIONS
        and net_wire.hexkey(doc["ticket"])
        and type(doc["expires"]) is int
        and doc["expires"] > time.time(),
        "请使用有效的专用邀请文件。",
    )
    return doc


def _node_check(bundle):
    node = stores()["node"]
    access = net_wire.private_path(node / "access.json")
    pending = net_wire.private_path(node / "enrolling.json")
    require(not (access.exists() and pending.exists()), "工位存在两份登记记录，请核对原机。")
    if access.exists():
        net_wire.identity(node)
        saved = net_wire.load(access)
        if bundle:
            # Local publication may have failed after the ticket was consumed.
            doc = net_wire.load(net_wire.private_path(Path(bundle)))
            require(
                saved["invitation"] == sha256(persist_archive.encode(doc)).hexdigest(),
                "请选择该工位原配对文件。",
            )
        return saved
    doc = _invitation(bundle)
    if pending.exists():
        original = net_wire.load(pending)
        require(
            all(original.get(k) == doc[k] for k in doc if k not in ("ticket", "expires")),
            "请使用同一中央机、证书和工位的配对文件。",
        )
    return doc


def _runtime():
    from lab.cluster import executable

    files = [Path(executable(n)) for n in ("postgres", "initdb", "pg_ctl")]
    files.extend(
        [BASE / "public/index.html", BASE / "node_modules/@ffprobe-installer/win32-x64/ffprobe.exe"]
    )
    return all(f.is_file() and f.stat().st_size > 0 for f in files) and sys.version_info[:2] == (3, 12)


def check(role="desk", host="127.0.0.1", port=8743, bundle=""):
    checks = []

    def probe(key, title, action, good, bad, soft=False):
        try:
            ok = action() is not False
        except Exception:
            ok = False
        checks.append(
            dict(
                id=key,
                label=title,
                status="PASS" if ok else ("WARN" if soft else "FAIL"),
                detail=good if ok else bad,
            )
        )

    probe(
        "os",
        "操作系统",
        lambda: (
            sys.platform == "win32"
            and sys.maxsize > 2**32
            and platform.machine().upper() in ("AMD64", "X86_64")
            and sys.getwindowsversion().build >= 17763
        ),
        "Windows x64",
        "请使用受支持的 Windows x64 系统。",
    )
    probe("files", "程序组件", _runtime, "数据库、前端与媒体工具齐全", "缺少程序文件，请重新核验安装包。")
    probe("folder", "本机数据目录", _paths, "可写，程序与数据分开", "检查用户权限、目录链接和可写空间。")
    probe(
        "free",
        "可用空间",
        lambda: shutil.disk_usage(local()).free >= 2 * 1024**3,
        "至少 2 GiB，试运行前仍需估算录像容量",
        "数据盘至少要有 2 GiB 余量。",
    )
    probe("loopback", "本机通信", lambda: _loopback(), "回环端口可用", "检查本机网络和防火墙。")
    probe(
        "role",
        "部署角色",
        lambda: role in ROLES and _matching_role(role),
        "与本机配置一致",
        "检测到原角色资料或部署尚未完成。请选择原用途继续，勿覆盖已有目录。",
    )
    if role == "hub":
        probe(
            "address",
            "中央服务地址",
            lambda: _check_listener(host, port),
            "端口空闲或本机已部署的中央服务正在监听",
            "请核对此机私网 IPv4 和 1024 至 65535 的空闲端口。中断后应填写原地址和原端口。",
        )
        probe(
            "network",
            "局域网",
            lambda: not host.startswith("127."),
            "使用私网地址，请单独验证防火墙",
            "回环地址只允许本机演练。",
            True,
        )
    if role == "node":
        probe(
            "node",
            "工位登记",
            lambda: _node_check(bundle),
            "登记资料可读，连接时校验证书",
            "请核对原工位编号和配对文件。邀请过期且尚未绑定时，请在原中央机重新签发。",
        )
    checks.append(
        dict(
            id="hardware",
            label="现场设备",
            status="WARN",
            detail="模拟相机、秤和扫码枪，真实硬件须在现场复验。",
        )
    )
    return dict(ok=all(r["status"] != "FAIL" for r in checks), checks=checks)


def _loopback():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)


def _new_hub(host, port):
    # All components are private until the stage directory is atomically published.
    # Publish the hub last. Its presence means all three backup items have moved.
    root = settings()
    stage = _staging()
    parts = {"key": "Escrow.key", "vault": "Copies", "ledger": "Ledger"}
    if not stage.exists():
        require(
            not any(net_wire.private_path(root / name).exists() for name in parts.values()),
            "已有备份或恢复密钥，未找到配套中央库。请核对原目录或使用隔离恢复。",
        )
        with tempfile.TemporaryDirectory(dir=root, prefix=".hub-init-") as scratch:
            package = Path(scratch) / "package"
            package.mkdir()
            home = package / "Hub"
            net_hub.initialize(home, host, port)
            dr_archive.configure(home, **{k: package / name for k, name in parts.items()})
            policy = net_wire.load(home / dr_archive.CONFIG)
            policy.update({k: str(root / name) for k, name in parts.items()})
            persist_archive.atomic(home / dr_archive.CONFIG, persist_archive.encode(policy))
            package.rename(stage)

    home = net_wire.private_path(stage / "Hub")
    endpoint = net_hub.profile(home)
    require(endpoint["host"] == host and endpoint["port"] == port, "请使用上次部署的地址和端口。")
    policy = net_wire.load(net_wire.private_path(home / dr_archive.CONFIG))
    origins = {}
    for k, name in parts.items():
        src = net_wire.private_path(stage / name)
        dest = net_wire.private_path(root / name)
        require(
            policy[k] == str(dest) and src.exists() != dest.exists(),
            "部署目录有冲突。请保留原件，核对备份、清单和密钥。",
        )
        origins[k] = src if src.exists() else dest
    # Check the saved key and sealed owner before completing an interrupted move.
    dr_archive._vault(home, {**policy, **{k: str(v) for k, v in origins.items()}})
    for k, name in parts.items():
        if origins[k].parent == stage:
            origins[k].rename(root / name)
    home.rename(stores()["hub"])
    stage.rmdir()


def _enroll(node, bundle):
    from pilot.persist_service import locked

    pending = net_wire.private_path(node / "enrolling.json")
    if pending.exists():
        # A timeout may have left the device registered remotely. A replacement ticket
        # can only update the invitation digest, never the station or its credentials.
        with locked(node):
            invitation = _node_check(bundle)
            proposal = net_wire.load(pending)
            pin = sha256(persist_archive.encode(invitation)).hexdigest()
            if proposal["invitation"] != pin:
                proposal["invitation"] = pin
                persist_archive.atomic(pending, persist_archive.encode(proposal))
    net_wire.enroll(node, Path(bundle))


def _provision(role, host, port, bundle):
    if role == "hub":
        home = stores()["hub"]
        if not home.exists():
            _new_hub(host, port)
        endpoint = net_hub.profile(home)
        require(endpoint["host"] == host and endpoint["port"] == port, "已有中央库地址不同，请核查原配置。")
        if not dr_archive.status(home)["enabled"]:
            dr_archive.configure(
                home, settings() / "Copies", settings() / "Escrow.key", ledger=settings() / "Ledger"
            )
        dr_archive.backup(home)
        require(dr_archive.status(home)["last_success"] > 0, "首次备份未成功。")
    elif role == "node":
        node = stores()["node"]
        if not (node / "access.json").exists():
            _enroll(node, bundle)
        net_wire.identity(node)
        endpoint = net_wire.load(node / "access.json")
        host, port = endpoint["host"], endpoint["port"]
    else:
        host, port = "", 0
    persist_archive.atomic(
        _profile_path(), persist_archive.encode(dict(format=1, role=role, host=host, port=port))
    )
    return profile()


def deploy(role="desk", host="127.0.0.1", port=8743, bundle=""):
    try:
        with changing():
            version()
            require(profile() is None, "本机已经完成部署，请从运维中心启动。")
            report = check(role, host, port, bundle)
            for item in report["checks"]:
                require(item["status"] != "FAIL", item["detail"])
            return _provision(role, host, port, bundle)
    except Exception as exc:
        if type(exc) is ValueError and str(exc).endswith("。"):
            raise
        raise ValueError("部署未完成，请检查邀请有效期、网络和备份路径，保留原目录重试。") from exc


def invite(station, destination):
    try:
        with changing():
            data = profile()
            require(data and data["role"] == "hub", "请在中央机生成配对文件。")
            out = net_wire.private_path(Path(destination))
            require(
                out.suffix.lower() == ".json"
                and not out.is_relative_to(settings())
                and not out.is_relative_to(stores()["business"])
                and not out.is_relative_to(Path(data["root"])),
                "请在程序和数据目录之外保存新的 JSON 文件。",
            )
            return net_hub.issue(Path(data["hub"]), station, out)
    except Exception as exc:
        raise ValueError(
            "未生成配对文件。请核对工位是否已登记，并在程序和数据目录之外指定新文件。"
        ) from exc


def launch(role=None):
    try:
        with changing():
            data = profile()
            require(data, "请先完成部署。")
            role = role or data["role"]
            require(
                role == data["role"] or (data["role"] in ("hub", "node") and role == "desk"), "当前安装不提供该角色。"
            )
            env = os.environ.copy()
            for key in list(env):
                if key.startswith(("SHIP_", "P1_", "PYTHON", "CELERY_", "P2_REDIS_")):
                    del env[key]
            if role == "desk" and data["hub"]:
                env["SHIP_HUB_HOME"] = data["hub"]
            if role == "desk" and data["role"] == "node":
                env["SHIP_NODE_HOME"] = data["node"]
            args = {
                "desk": ["pilot", "--open"],
                "hub": ["pilot.dr_runtime", "--home", data["hub"], "--console"],
                "node": ["pilot.net_node", "run", "--home", data["node"]],
            }[role]
            exe = Path(sys.executable).with_name("python.exe")
            subprocess.Popen(
                [str(exe), "-E", "-s", "-B", "-X", "utf8", "-m", *args],
                env=env,
                cwd=BASE,
                creationflags=subprocess.CREATE_NEW_CONSOLE,
            )
    except Exception as exc:
        raise ValueError("启动失败，请确认本机部署记录和当前版本。") from exc


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("profile", "check", "deploy", "launch", "version", "rollback"))
    p.add_argument("--role", choices=ROLES)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8743)
    p.add_argument("--bundle", default="")
    args = p.parse_args()
    try:
        if args.action in ("deploy", "check"):
            data = (deploy if args.action == "deploy" else check)(
                args.role or "desk", args.host, args.port, args.bundle
            )
        elif args.action == "launch":
            data = launch(args.role)
        else:
            data = {"profile": profile, "version": version, "rollback": rollback}[args.action]()
        print(json.dumps(data, ensure_ascii=False))
        return 0 if not data or data.get("ok", True) else 3
    except Exception as exc:
        print(
            str(exc) if type(exc) is ValueError and str(exc).endswith("。") else "部署记录异常。",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

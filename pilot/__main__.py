"""Launch an isolated pilot lab, with D01-D30 workflows available."""

import argparse
import json
import os
import subprocess
import tempfile
import time
import webbrowser
from contextlib import contextmanager
from pathlib import Path

import httpx

from lab.cluster import temporary
from lab.runtime import laboratory
from lab.server import serve
from phase3 import MODULES
from phase3.runtime import running


@contextmanager
def identity_mode(env, args):
    if args.engineering or any(
        value for name, value in vars(args).items() if name.endswith("_test") and name != "identity_test"
    ):
        yield None
        return
    import msvcrt

    from pilot.identity import protect

    folder = (
        env.root
        if args.identity_test or args.smoke
        else Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ShipPilot"
    )
    folder.mkdir(exist_ok=True, parents=True)
    with (folder / "identity.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError("本机工作台已在运行，请使用原启动窗口。") from exc
        yield protect(env, folder / "accounts.sqlite3")


@contextmanager
def workspace(args):
    from contextlib import nullcontext

    from pilot.persist_service import Repository, home_path, locked

    test = (
        args.storage_test
        or getattr(args, "continuity_test", False)
        or getattr(args, "switch_test", False)
        or getattr(args, "trial_test", False)
        or getattr(args, "fault_test", False)
        or getattr(args, "readiness_test", False)
        or getattr(args, "field_test", False)
        or getattr(args, "live_test", False)
        or getattr(args, "fleet_test", False)
        or getattr(args, "network_test", False)
    )
    if test or not (
        args.smoke or args.engineering or any(v for k, v in vars(args).items() if k.endswith("_test"))
    ):
        with tempfile.TemporaryDirectory(prefix="store-") if test else nullcontext(home_path()) as folder:
            home = Path(folder)
            print("本机模拟工作台，业务数据保存在", home, flush=True)
            with locked(home):
                repo = Repository(
                    home,
                    None if test else os.getenv("SHIP_BACKUP_DIR") or None,
                    witness_root=None if test else os.getenv("SHIP_WITNESS_DIR"),
                )
                if not test and os.getenv("SHIP_ST03_FEED"):
                    repo.station_feed = Path(os.environ["SHIP_ST03_FEED"])
                if getattr(args, "network_test", False):
                    from pilot.net_hub import exercise

                    repo.network_home = home / "network-exercise"
                    repo.network_fixture = True
                    exercise(repo.network_home)
                elif not test and os.getenv("SHIP_HUB_HOME"):
                    from pilot.net_hub import profile

                    repo.network_home = Path(os.environ["SHIP_HUB_HOME"])
                    profile(repo.network_home)
                if not test and os.getenv("SHIP_NODE_HOME"):
                    from pilot.net_wire import identity

                    if repo.network_home:
                        raise RuntimeError("工位与中央角色不可混用。")
                    repo.node_home = Path(os.environ["SHIP_NODE_HOME"])
                    repo.node_station = identity(repo.node_home)["station"]
                with repo.live() as env:
                    if getattr(args, "fleet_test", False):
                        # Stable initial telemetry for the temporary browser fixture only.
                        env.supervisor.simulated_usage = 60
                    yield env, env.accounts
        return
    print("临时模拟环境，退出后清理。", flush=True)
    with (
        tempfile.TemporaryDirectory(prefix="assist-") as folder,
        temporary() as owner,
        laboratory(owner, Path(folder), pilot=True) as env,
        identity_mode(env, args) as accounts,
    ):
        yield env, accounts


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--open", action="store_true")
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--ui-test", action="store_true")
    parser.add_argument("--station-test", action="store_true")
    parser.add_argument("--shift-test", action="store_true")
    parser.add_argument("--rig-test", action="store_true")
    parser.add_argument("--endurance-test", action="store_true")
    parser.add_argument("--appeal-test", action="store_true")
    parser.add_argument("--workbench-test", choices=("floor", "cases", "manage", "handoff", "layout"))
    parser.add_argument("--trial-test", action="store_true")
    parser.add_argument("--fault-test", action="store_true")
    parser.add_argument("--readiness-test", action="store_true")
    parser.add_argument("--field-test", action="store_true")
    parser.add_argument("--live-test", action="store_true")
    parser.add_argument("--fleet-test", action="store_true")
    parser.add_argument("--network-test", action="store_true")
    parser.add_argument("--switch-test", action="store_true")
    parser.add_argument("--storage-test", action="store_true")
    parser.add_argument("--continuity-test", action="store_true")
    parser.add_argument("--identity-test", action="store_true")
    parser.add_argument("--engineering", action="store_true")
    args = parser.parse_args()
    for key in (
        "P2_REDIS_URL",
        "CELERY_BROKER_URL",
        "CELERY_BROKER_READ_URL",
        "CELERY_BROKER_WRITE_URL",
        "CELERY_CONFIG_MODULE",
        "CELERY_RESULT_BACKEND",
    ):
        os.environ.pop(key, None)
    with (
        workspace(args) as (env, accounts),
        serve(env.app) as url,
        running(env),
    ):
        link = url + "/?pilot=1#" + env.session
        product = url + "/?desk=shipping#" + env.session
        if accounts:
            product = url + "/"
            if (
                args.identity_test
                or args.storage_test
                or args.continuity_test
                or args.switch_test
                or args.trial_test
                or args.fault_test
                or args.readiness_test
                or args.field_test
                or args.live_test
                or args.fleet_test
                or args.network_test
            ):
                script = (
                    "tests/net-ui.cjs"
                    if args.network_test
                    else "tests/fleet-ui.cjs"
                    if args.fleet_test
                    else "tests/live-ui.cjs"
                    if args.live_test
                    else "tests/field-ui.cjs"
                    if args.field_test
                    else "tests/readiness-ui.cjs"
                    if args.readiness_test
                    else "tests/fault-ui.cjs"
                    if args.fault_test
                    else "tests/trial-ui.cjs"
                    if args.trial_test
                    else "tests/switch-ui.cjs"
                    if args.switch_test
                    else "tests/continuity-ui.cjs"
                    if args.continuity_test
                    else "tests/storage-ui.cjs"
                    if args.storage_test
                    else "tests/identity-ui.cjs"
                )
                subprocess.run(
                    ["node", script],
                    env=dict(os.environ, P1_URL=product, IAM_SETUP=accounts.bootstrap),
                    timeout=600,
                    check=True,
                )
                if env.stamp_errors or env.shadow_errors or env.assist.failures:
                    raise RuntimeError((env.stamp_errors, env.shadow_errors, env.assist.failures))
                return
            if accounts.bootstrap and not args.smoke:
                print("首次创建管理员，请在本机登录页输入初始化码。", accounts.bootstrap, flush=True)
        if args.workbench_test:
            subprocess.run(
                ["node", "tests/workbench-ui.cjs", args.workbench_test],
                env=dict(os.environ, P1_URL=product),
                timeout=350,
                check=True,
            )
            if env.stamp_errors or env.shadow_errors or env.assist.failures:
                raise RuntimeError((env.stamp_errors, env.shadow_errors, env.assist.failures))
            return
        if args.smoke:
            if tuple(env.third_modules) != MODULES:
                raise RuntimeError("MISSING_MODULES")
            contract = json.loads(
                (Path(__file__).resolve().parents[1] / "contracts/pilot.json").read_text("utf8")
            )
            routes = {
                f"{verb} {r.path}"
                for r in env.app.routes
                if getattr(r, "path", "").startswith("/pilot/")
                for verb in r.methods
            }
            if routes != set(contract["routes"]):
                raise RuntimeError(("ROUTE_MISMATCH", routes.symmetric_difference(contract["routes"])))
            with httpx.Client(base_url=url, trust_env=False) as h:
                if (
                    not h.get("/readyz").json()["ready"]
                    or not h.get("/identity/status").json()["setup"]
                    or h.get("/lab/state").status_code != 401
                    or not h.get("/").is_success
                ):
                    raise RuntimeError("SMOKE")
                print("试点模拟临时环境启动通过", env.assist.mode)
            return
        if (
            args.ui_test
            or args.station_test
            or args.shift_test
            or args.rig_test
            or args.endurance_test
            or args.appeal_test
        ):
            script = "tests/pilot-station.cjs" if args.station_test else "tests/pilot-ui.cjs"
            if args.shift_test:
                script = "tests/shift-ui.cjs"
            if args.appeal_test:
                script = "tests/appeal-ui.cjs"
            elif args.endurance_test:
                script = "tests/endurance-ui.cjs"
            elif args.rig_test:
                script = "tests/rig-ui.cjs"
            subprocess.run(["node", script], env=dict(os.environ, P1_URL=link), timeout=320, check=True)
            if env.stamp_errors or env.shadow_errors or env.assist.failures:
                raise RuntimeError((env.stamp_errors, env.shadow_errors, env.assist.failures))
            return
        if not args.engineering:
            link = product
        print("本机地址请勿转发，按 Ctrl+C 退出。", link, flush=True)
        if args.open:
            webbrowser.open(link)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()

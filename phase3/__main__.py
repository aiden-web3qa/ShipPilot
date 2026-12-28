"""Launch an isolated third-stage lab, with D01-D30 workflows available."""

import argparse
import json
import os
import subprocess
import tempfile
import time
import webbrowser
from pathlib import Path

import httpx

from lab.cluster import temporary
from lab.runtime import laboratory
from lab.server import serve
from phase3 import MODULES
from phase3.runtime import running


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--open", action="store_true")
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--ui-test", action="store_true")
    args = parser.parse_args()
    print("正在启动三期联调台。仅允许模拟数据，正常退出时清理本次会话。", flush=True)
    with (
        tempfile.TemporaryDirectory(prefix="assist-") as folder,
        temporary() as owner,
        laboratory(owner, Path(folder), phase3=True) as env,
        serve(env.app) as url,
        running(env),
    ):
        link = url + "/#" + env.session
        if args.smoke:
            if tuple(env.third_modules) != MODULES:
                raise RuntimeError("MISSING_MODULES")
            contract = json.loads(
                (Path(__file__).resolve().parents[1] / "contracts/phase3.json").read_text("utf8")
            )
            routes = {
                f"{verb} {r.path}"
                for r in env.app.routes
                if getattr(r, "path", "").startswith("/v3/")
                for verb in r.methods
            }
            if routes != set(contract["routes"]):
                raise RuntimeError(("ROUTE_MISMATCH", routes.symmetric_difference(contract["routes"])))
            with httpx.Client(base_url=url, trust_env=False) as h:
                if (
                    not h.get("/readyz").json()["ready"]
                    or not h.get("/lab/state", headers={"X-Lab-Key": env.session}).json()["phase3"]
                    or not h.get("/").is_success
                ):
                    raise RuntimeError("SMOKE")
                print("三期临时环境启动通过", env.assist.mode)
            return
        if args.ui_test:
            subprocess.run(
                ["node", "tests/p3-ui.cjs"], env=dict(os.environ, P1_URL=link), timeout=320, check=True
            )
            if env.stamp_errors or env.shadow_errors:
                raise RuntimeError((env.stamp_errors, env.shadow_errors))
            return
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

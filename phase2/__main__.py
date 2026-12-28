"""Launch an isolated second-stage lab, with D01-D30 workflows available."""

import argparse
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
from phase2.runtime import running


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--open", action="store_true")
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--ui-test", action="store_true")
    args = parser.parse_args()
    print("正在启动二期联调台。仅允许模拟数据，正常退出时清理本次会话。", flush=True)
    with (
        tempfile.TemporaryDirectory(prefix="assist-") as folder,
        temporary() as owner,
        laboratory(owner, Path(folder), phase2=True) as env,
        serve(env.app) as url,
        running(env),
    ):
        link = url + "/#" + env.session
        if args.smoke:
            with httpx.Client(base_url=url, trust_env=False) as h:
                if (
                    not h.get("/readyz").json()["ready"]
                    or not h.get("/lab/state", headers={"X-Lab-Key": env.session}).json()["phase2"]
                    or not h.get("/").is_success
                ):
                    raise RuntimeError("SMOKE")
                print("二期临时环境启动通过", env.assist.mode)
            return
        if args.ui_test:
            subprocess.run(
                ["node", "tests/p2-ui.cjs"], env=dict(os.environ, P1_URL=link), timeout=190, check=True
            )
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

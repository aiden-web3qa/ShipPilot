"""Disposable desktop lab. Run with python -m lab --open."""

import argparse
import os
import subprocess
import tempfile
import time
import webbrowser
from pathlib import Path

from lab.cluster import temporary
from lab.runtime import laboratory
from lab.server import serve
from worker.anchor import run_pending


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("--open", action="store_true")
    cli.add_argument("--ui-test", action="store_true")
    cli.add_argument("--smoke", action="store_true")
    args = cli.parse_args()
    print("正在启动模拟环境。数据仅在本次会话有效。", flush=True)
    with (
        tempfile.TemporaryDirectory(prefix="ship-demo-") as path,
        temporary() as owner,
        laboratory(owner, Path(path)) as env,
        serve(env.app) as url,
    ):
        private_url = url + "/#" + env.session
        if args.ui_test:
            from threading import Event, Thread

            done = Event()

            def process():
                while not done.wait(0.4):
                    env.exports.once()

            t = Thread(target=process, daemon=True)
            t.start()
            try:
                subprocess.run(
                    ["node", "tests/ui.cjs"],
                    check=True,
                    env=dict(os.environ, P1_URL=private_url),
                    timeout=260,
                )
            finally:
                done.set()
                t.join(10)
            return
        if args.smoke:
            import httpx

            with httpx.Client(base_url=url, trust_env=False) as c:
                if (
                    c.get("/readyz").json()["ready"]
                    and c.get("/").is_success
                    and c.get("/lab/state", headers={"X-Lab-Key": env.session}).is_success
                ):
                    print("本机联调检查通过")
                    return
                raise RuntimeError("smoke")
        print("本机临时地址，请勿分享。按 Ctrl+C 关闭并清理本次数据。", private_url, flush=True)
        if args.open:
            webbrowser.open(private_url)
        try:
            while True:
                time.sleep(2)
                try:
                    from worker.reevaluate import drain

                    env.exports.once()
                    drain(env.dsns["worker"], "DEMO")
                    run_pending(env.dsns, "DEMO", env.vault, env.anchor_sign)
                except Exception as exc:
                    print("后台任务失败，已保留待重试。", type(exc).__name__)
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()

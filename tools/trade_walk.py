"""Order-center acceptance, with local accounts and an isolated temporary installation."""

import json
import os
import secrets
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from lab.server import serve
from phase3.runtime import running
from pilot.identity_policy import project
from pilot.persist_service import Repository, locked


def team(env):
    users = {}
    _, admin = env.accounts.dispatch(
        "setup",
        dict(
            code=env.accounts.bootstrap,
            username="tradeadmin",
            password=secrets.token_urlsafe(20) + "a1!",
            display="测试账号管理",
        ),
    )
    for desk, role in (
        ("shipping", "PACKER"),
        ("returns", "RECEIVER"),
        ("service", "SERVICE"),
        ("risk", "RISK"),
        ("manage", "SUPERVISOR"),
        ("ops", "OPS"),
    ):
        name = "trade" + desk
        temp = secrets.token_urlsafe(20) + "a1!"
        password = secrets.token_urlsafe(20) + "b2!"
        env.accounts.dispatch(
            "create",
            dict(
                username=name,
                display={
                    "manage": "模拟主管",
                    "service": "模拟售后",
                    "shipping": "模拟打包员",
                    "returns": "模拟收件员",
                    "risk": "模拟复核员",
                    "ops": "模拟运维",
                }[desk],
                roles=[role],
                password=temp,
                reason="订单中心独立验收",
                expires_at=None,
            ),
            admin,
        )
        _, session = env.accounts.dispatch("login", dict(username=name, password=temp))
        env.accounts.dispatch("password", dict(current=temp, password=password), session)
        users[desk] = dict(username=name, password=password)
    project(env)
    return users


def walk(output):
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    with TemporaryDirectory(prefix="trade-") as folder:
        home = Path(folder)
        with locked(home), Repository(home).live() as env, serve(env.app) as url, running(env):
            users = team(env)
            subprocess.run(
                ["node", "tests/trade-ui.cjs"],
                check=True,
                timeout=960,
                env=dict(
                    os.environ, TRADE_USERS=json.dumps(users), TRADE_URL=url, TRADE_REPORT=str(output)
                ),
            )


if __name__ == "__main__":
    walk(Path(sys.argv[1]))

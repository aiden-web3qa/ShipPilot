"""Exercise evidence handoff in the authenticated order center with simulated devices."""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg

from lab.server import serve
from phase3.runtime import running
from pilot.persist_service import Repository, locked
from pilot.trade_write import generate
from tools.trade_walk import team


def walk(output):
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    with TemporaryDirectory(prefix="trade-") as folder:
        home = Path(folder)
        with locked(home), Repository(home).live() as env, serve(env.app) as url, running(env):
            users = team(env)
            with env.freeze, psycopg.connect(env.owner) as c:
                generate(c, 773, "2026-06-01", 1000)
                env.repo.change()
            subprocess.run(
                ["node", "tests/dossier-ui.cjs"],
                check=True,
                timeout=960,
                env=dict(
                    os.environ, TRADE_USERS=json.dumps(users), TRADE_URL=url, TRADE_REPORT=str(output)
                ),
            )


if __name__ == "__main__":
    walk(Path(sys.argv[1]))

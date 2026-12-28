"""Run one isolated browser walk with no access to a live warehouse."""

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from pilot.__main__ import running, serve, workspace


def walk(group, root):
    if group not in ("control", "cases", "floor", "login"):
        raise ValueError("Unknown warehouse walkthrough")
    secure = group == "login"
    for k in list(os.environ):
        if k.startswith("CELERY_") or k == "P2_REDIS_URL":
            os.environ.pop(k)
    args = SimpleNamespace(storage_test=False, smoke=True, engineering=not secure, identity_test=secure)
    with workspace(args) as (env, accounts), serve(env.app) as url, running(env):
        address = url + "/" if secure else url + "/?desk=shipping#" + env.session
        subprocess.run(
            ["node", "tests/warehouse-ui.cjs", group],
            check=True,
            timeout=420,
            env=dict(
                os.environ,
                P1_URL=address,
                IAM_SETUP=accounts.bootstrap if accounts else "",
                WAREHOUSE_REPORT=str(root.resolve()),
            ),
        )
        if env.stamp_errors or env.shadow_errors or env.assist.failures:
            raise RuntimeError((env.stamp_errors, env.shadow_errors, env.assist.failures))


if __name__ == "__main__":
    walk(sys.argv[1], Path(sys.argv[2]))

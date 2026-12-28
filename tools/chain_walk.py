"""Exercise the actual installed or source gateway against a disposable warehouse only."""

import json
import os
import secrets
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from lab.server import serve
from phase3.runtime import running
from pilot.persist_service import Repository, locked


def seed(accounts):
    users = []
    root = secrets.token_urlsafe(20) + "1!"
    _, admin = accounts.dispatch(
        "setup", dict(code=accounts.bootstrap, username="controlqa", password=root, display="验收管理员")
    )
    for name, role in [("packerqa", "PACKER"), ("returnqa", "RECEIVER"), ("managerqa", "SUPERVISOR")]:
        password = secrets.token_urlsafe(20) + "1!"
        tmp = secrets.token_urlsafe(20) + "2!"
        accounts.dispatch(
            "create",
            dict(
                username=name,
                display=name,
                password=tmp,
                roles=[role],
                reason="隔离岗位检查",
                expires_at=None,
            ),
            admin,
        )
        _, session = accounts.dispatch("login", dict(username=name, password=tmp))
        accounts.dispatch("password", dict(current=tmp, password=password), session)
        users.append(dict(username=name, password=password))
    return users


def walk(script, node):
    with TemporaryDirectory(prefix="walk-") as folder:
        home = Path(folder).resolve()
        with locked(home):
            repo = Repository(home)
            with repo.live() as env, serve(env.app) as url, running(env):
                from pilot.identity_policy import project

                users = seed(env.accounts)
                project(env)
                print("Temporary ST-03, RC-02 and supervisor active", flush=True)
                browser = os.environ.copy()
                for name in ("USERPROFILE", "LOCALAPPDATA", "APPDATA", "PATH", "TEMP", "TMP"):
                    if "CHAIN_BROWSER_" + name in browser:
                        browser[name] = browser.pop("CHAIN_BROWSER_" + name)
                subprocess.run(
                    [node, str(script)],
                    cwd=script.parent.parent,
                    check=True,
                    env={**browser, "P1_URL": url, "CHAIN_USERS": json.dumps(users)},
                )
                if not getattr(repo, "chain", None):
                    raise RuntimeError("Missing station service")
                if repo.chain:
                    for station in ("ST-03", "RC-02"):
                        rows = repo.chain.rows(station)
                        if not any(r["state"] == "SYNCED" and r["mode"] == "SIMULATED" for r in rows):
                            raise RuntimeError("Missing synchronized warehouse record")
                        for row in rows:
                            if row["state"] == "SYNCED":
                                print(
                                    json.dumps(
                                        dict(
                                            station=station,
                                            state=row["state"],
                                            net_g=row["net_g"],
                                            receipt=row["receipt"],
                                            digest=row["digest"],
                                            files=len(row["files"]),
                                            weights=row["weights"],
                                        )
                                    )
                                )


if __name__ == "__main__":
    walk(
        Path(sys.argv[1]).resolve() if sys.argv[1:] else Path("tests/chain-ui.cjs").resolve(),
        sys.argv[2] if len(sys.argv) > 2 else "node",
    )

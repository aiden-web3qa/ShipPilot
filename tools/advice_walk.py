"""Authenticated browser walk. No remote requests. Only the outbound model is a test double."""

import base64
import json
import os
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import psycopg

from lab.server import serve
from pilot import advice_model as model
from pilot.persist_service import Repository, locked
from pilot.trade_write import generate
from tests.dossier_flow import NOTE, Session
from tools.advice_sample import samples
from tools.trade_walk import team


def walk(output):
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    sent = []

    def offline(pictures):
        sent.append(len(pictures))
        time.sleep(5.5)
        row = dict(
            model.EXAMPLE,
            quality="CLEAR",
            product="ORANGE",
            mark="BROWN_PATCH",
            zone="MC",
            confidence="MEDIUM",
        )
        return dict(
            frames=model.parse(json.dumps(dict(frames=[row])), len(pictures)),
            model="cloud-contract-stub",
            tokens=0,
        )

    with (
        TemporaryDirectory(prefix="vision-") as folder,
        patch.object(model, "cloud", offline),
        patch.object(model,"_CREDENTIALS",("https://astra.invalid/v1/chat/completions","synthetic-test-only")),
        patch.dict(os.environ, SHIP_AI_CLOUD="1", SHIP_AI_DAILY="1"),
    ):
        home = Path(folder)
        with locked(home), Repository(home).live() as env, serve(env.app) as url:
            users = team(env)
            with env.freeze, psycopg.connect(env.owner) as c:
                generate(c, 773, "2026-06-01", 1000)
                env.repo.change()
            with ExitStack() as stack:
                lab = Session(env, url, stack, users)
                for raw in samples()[:2]:
                    lab.post("service", "submit", 1, oid=1, note=NOTE, image=base64.b64encode(raw).decode())
            client_env = dict(
                os.environ, TRADE_USERS=json.dumps(users), TRADE_URL=url, TRADE_REPORT=str(output)
            )
            client_env.pop("DEEPSEEK_API_KEY", None)
            subprocess.run(["node", "tests/advice-ui.cjs"], check=True, timeout=960, env=client_env)
            if sent != [1]:
                raise ValueError("Expected exactly one simulated provider call with a single photo")


if __name__ == "__main__":
    walk(Path(sys.argv[1]))

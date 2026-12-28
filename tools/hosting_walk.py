"""Real loopback TLS, a disposable repository and an in-process reverse proxy. No external API."""

import base64
import hashlib
import ipaddress
import json
import os
import secrets
import ssl
import subprocess
import sys
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import uvicorn

from lab.server import serve
from pilot.hosted import Boundary, Site
from pilot.hosting_cost import Ledger
from pilot.net_hub import create_cert, ser, x509
from pilot.persist_service import Repository, locked
from tools.baseline_report import require
from tools.trade_walk import team


def walk(output):
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    with TemporaryDirectory(prefix="host-") as folder:
        base = Path(folder)
        key, crt, _ = create_cert(ipaddress.ip_address("127.0.0.1"))
        (base / "test.key").write_bytes(key)
        ca = base / "test.crt"
        ca.write_bytes(crt)
        public = (
            x509.load_pem_x509_certificate(crt)
            .public_key()
            .public_bytes(ser.Encoding.DER, ser.PublicFormat.SubjectPublicKeyInfo)
        )
        pin = base64.b64encode(hashlib.sha256(public).digest()).decode()
        cfg = partial(uvicorn.Config, ssl_certfile=str(ca), ssl_keyfile=str(base / "test.key"))
        site = Site(
            dict(
                domain="warehouse.example.org",
                allow=["192.0.2.0/24"],
                daily=30,
                tariff=dict(
                    currency="CNY", in_rate=2000000, out_rate=8000000, month_limit=10000000, reserve=1000000
                ),
            ),
            secrets.token_hex(32),
        )
        home = base / "business"
        with locked(home), Repository(home, base / "snapshots", interval=10, keep=14).live() as env:
            users = team(env)
            env.repo.site = site
            ledger = env.repo.meter = Ledger(base, site.tariff)
            ledger.book("ok", 30)
            ledger.finish("ok", dict(prompt_tokens=1000, completion_tokens=1000, total_tokens=2000), True)
            ledger.book("lost", 30)
            ledger.finish("lost", None, False)
            app = Boundary(env.app, site)

            async def reverse(scope, receive, send):
                if scope["type"] == "http":
                    headers = dict(scope["headers"])
                    require(scope["scheme"] == "https", "HTTPS hosting check failed")
                    if headers.get(b"origin") == b"https://" + headers[b"host"]:
                        headers[b"origin"] = ("https://" + site.host).encode()
                    headers.update(
                        {
                            b"host": site.host.encode(),
                            b"x-ship-guard": site.guard,
                            b"x-ship-ip": b"192.0.2.1",
                            b"x-forwarded-proto": b"https",
                        }
                    )
                    scope = dict(scope, headers=list(headers.items()))
                await app(scope, receive, send)

            reverse.state = env.app.state
            with patch.object(uvicorn, "Config", cfg), serve(reverse) as url:
                url = url.replace("http://", "https://")
                with httpx.Client(
                    base_url=url, trust_env=False, verify=ssl.create_default_context(cafile=str(ca))
                ) as c:
                    require(c.get("/").status_code == 200, "HTTPS hosting check failed")
                    require(c.get("/hosting/state").status_code in (401, 403), "HTTPS hosting check failed")
                    require(c.post("/identity/setup").status_code == 403, "HTTPS hosting check failed")
                    require(c.get("/storage/state").status_code == 403, "HTTPS hosting check failed")
                child = dict(
                    os.environ,
                    TRADE_USERS=json.dumps(users),
                    TRADE_URL=url,
                    TRADE_REPORT=str(output),
                    TEST_PIN=pin,
                )
                subprocess.run(["node", "tests/hosting-ui.cjs"], check=True, timeout=420, env=child)


if __name__ == "__main__":
    walk(Path(sys.argv[1]))

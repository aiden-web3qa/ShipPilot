"""Exercise a real fresh site and a reopened database, without a provider key."""

import secrets
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from lab.server import serve
from pilot.hosted import Site, open_site
from tools.baseline_report import require


def smoke():
    settings = dict(domain="pilot.example.org", allow=[], daily=10, tariff=None)
    secret = secrets.token_hex(32)
    account = ("smokeadmin", secrets.token_urlsafe(24) + "!4B")
    with TemporaryDirectory(prefix="host-start-") as root:
        for first in (True, False):
            site = Site(settings, secret)
            with open_site(Path(root), site, account if first else None) as app:
                app.state = app.app.state
                with serve(app) as url, httpx.Client(base_url=url, trust_env=False, timeout=25) as client:
                    require(client.get("/").status_code == 403, "HTTPS hosting check failed")
                    client.headers.update(
                        {
                            "host": site.host,
                            "x-ship-guard": secret,
                            "x-ship-ip": "127.0.0.1",
                            "x-forwarded-proto": "https",
                        }
                    )
                    require(client.get("/readyz").json()["ready"], "HTTPS hosting check failed")
                    require(client.get("/").status_code == 200, "HTTPS hosting check failed")
                    require(
                        client.get("/identity/status").json()["setup"] is False,
                        "HTTPS hosting check failed",
                    )
                    client.headers.update({"origin": "https://" + site.host, "x-workbench": "1"})
                    response = client.post(
                        "/identity/login", json=dict(username=account[0], password=account[1])
                    )
                    require(
                        response.status_code == 200 and "Secure" in response.headers["set-cookie"],
                        "HTTPS hosting check failed",
                    )
                    print("PASS", "fresh" if first else "reopened")


if __name__ == "__main__":
    smoke()

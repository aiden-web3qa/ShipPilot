"""Hosted boundary, cost controls, and the single backend-only recognition contract."""

import concurrent.futures
import json
from datetime import datetime, timezone

import httpx
import pytest
from starlette.requests import Request

from core.common import Problem
from pilot import advice_model as model
from pilot import hosting_cost as cost
from pilot.hosted import Site, credentials, domain, operations
from tests.advice_flow import envelope, stub

HOST = "warehouse.example.org"
GUARD = "a" * 64
CFG = dict(domain=HOST, allow=["192.0.2.0/24", "2001:db8::/32"], daily=12, tariff=None)
PRICE = dict(currency="CNY", in_rate=2000000, out_rate=4000000, month_limit=1000, reserve=200)
USE = dict(prompt_tokens=10, completion_tokens=15, total_tokens=25)


def request(path="/orders/state", method="POST", extra=None, dup=None, peer="127.0.0.1"):
    headers = {
        "host": HOST,
        "x-ship-guard": GUARD,
        "x-ship-ip": "192.0.2.3",
        "x-forwarded-proto": "https",
        "origin": "https://" + HOST,
    }
    headers.update(extra or {})
    items = [(k.encode(), v.encode()) for k, v in headers.items() if v is not None]
    if dup:
        items.append((dup.encode(), b"copy"))
    return Request(
        dict(type="http", headers=items, client=(peer, 1234), path=path, method=method, query_string=b"")
    )


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "x",
        None,
        True,
        "localhost",
        "10.0.0.1",
        "a.com.",
        "-a.com",
        "a-.com",
        "a.com-",
        "A.com",
        "x.com:443",
        "x.com/test",
        "a.com\n",
        "a;b.com",
        "*.com",
        "http://a.com",
        "a..com",
        "a" * 64 + ".com",
        "a.com\x00",
    ],
)
def test_domain(bad):
    with pytest.raises(ValueError):
        domain(bad)


@pytest.mark.parametrize(
    "changes",
    [
        dict(model="other"),
        dict(daily=0),
        dict(daily=True),
        dict(daily="10"),
        dict(daily=201),
        dict(allow="*"),
        dict(allow=[0]),
        dict(allow=["10.0.1.2/8"]),
        dict(allow=["127.0.0.1"] * 129),
    ],
)
def test_configuration(changes):
    with pytest.raises(ValueError):
        Site({**CFG, **changes}, GUARD)


@pytest.mark.parametrize("peer", ["192.0.2.1", "2001:db8::f"])
@pytest.mark.parametrize(
    "route", ["/", "/lab/state", "/identity/login", "/hosting/state", "/advice/state", "/dossier/state"]
)
def test_valid(peer, route):
    assert Site(CFG, GUARD).accepts(request(route, extra={"x-ship-ip": peer}))


@pytest.mark.parametrize(
    "path",
    [
        "/identity/setup",
        "/fault/start",
        "/switch/now",
        "/storage/restore",
        "/continuity/restore",
        "/network/reset",
        "/fleet/token",
        "/trial/debug",
        "/bucket/secret",
        "/lab/test",
        "//",
        "/orders/../lab",
        "/./lab",
        "/a\\b",
        "/\x01",
    ],
)
def test_hidden(path):
    assert not Site(CFG, GUARD).accepts(request(path))


@pytest.mark.parametrize("h", ["host", "x-ship-guard", "x-ship-ip", "x-forwarded-proto", "origin"])
def test_required(h):
    assert not Site(CFG, GUARD).accepts(request(extra={h: None}))


@pytest.mark.parametrize(
    "h",
    [
        "host",
        "x-ship-guard",
        "x-ship-ip",
        "x-forwarded-proto",
        "origin",
        "cookie",
        "content-length",
        "sec-fetch-site",
    ],
)
def test_duplicated(h):
    assert not Site(CFG, GUARD).accepts(request(extra={h: "copy"}, dup=h))


@pytest.mark.parametrize(
    "h",
    [
        "x-internal-key",
        "x-lab-key",
        "x-lab-proof",
        "x-contract-version",
        "authorization",
        "content-encoding",
        "upgrade",
        "sec-fetch-site",
        "origin",
        "host",
        "x-forwarded-proto",
        "x-ship-guard",
        "x-ship-ip",
    ],
)
def test_forged(h):
    assert not Site(CFG, GUARD).accepts(request(extra={h: "arbitrary"}))


def test_outside():
    site = Site(CFG, GUARD)
    assert not site.accepts(request(peer="192.0.2.1"))
    assert not site.accepts(request(extra={"x-ship-ip": "192.0.3.1"}))
    assert not site.accepts(request(method="PUT"))
    assert site.accepts(request(method="GET", extra={"origin": None}))


@pytest.mark.parametrize(
    "key",
    [
        "",
        "short",
        "a" * 513,
        "https://override.invalid\nabcdefghi",
        "some letters here",
        "密码测试测试测试测试",
    ],
)
def test_credentials_invalid(tmp_path, key):
    f = tmp_path / "astra"
    f.write_text(key, "utf8")
    f.chmod(0o600)
    with pytest.raises(ValueError):
        credentials(tmp_path)


def test_fixed(tmp_path, monkeypatch):
    f = tmp_path / "astra"
    f.write_text("disabled")
    f.chmod(0o600)
    assert credentials(tmp_path) is None
    f.write_text("synthetic-only")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://override.invalid")
    monkeypatch.setenv("SHIP_AI_MODEL", "other")
    assert credentials(tmp_path) == ("https://gugaapi.online/v1/chat/completions", "synthetic-only")
    assert (model.MODEL, model.EFFORT) == ("gpt-6.3-astra", "xhigh")


@pytest.mark.parametrize(
    "key,value,code",
    [
        ("model", "gpt-6.2-astra", "MODEL_MISMATCH"),
        ("model", "alias", "MODEL_MISMATCH"),
        ("reasoning_effort", "high", "EFFORT_MISMATCH"),
        ("reasoning_effort", None, "EFFORT_MISMATCH"),
    ],
)
def test_no_fallback(monkeypatch, key, value, code):
    called = []

    def reply(req):
        called.append(json.loads(req.content)["model"])
        return httpx.Response(200, json={**envelope(), key: value})

    stub(monkeypatch, reply)
    with pytest.raises(model.ProviderError, match=code):
        model.cloud([b"test"])
    assert called == ["gpt-6.3-astra"]


@pytest.mark.parametrize(
    "change",
    [
        dict(currency="XYZ"),
        dict(out_rate=1.5),
        dict(out_rate=0),
        dict(in_rate=True),
        dict(month_limit=10),
        dict(reserve=-1),
        dict(other=0),
        dict(reserve=2**63),
    ],
)
def test_invalid_prices(change):
    with pytest.raises(ValueError):
        cost.prices({**PRICE, **change})


@pytest.mark.parametrize(
    "usage,total",
    [
        (None, None),
        ({}, None),
        ({"total_tokens": 12}, 12),
        ({**USE, "total_tokens": 40}, 40),
        ({**USE, "completion_tokens": False}, 25),
        ({**USE, "total_tokens": -1}, None),
        ({**USE, "prompt_tokens": -1}, 25),
    ],
)
def test_unconfirmed(tmp_path, usage, total):
    ledger = cost.Ledger(tmp_path, PRICE)
    ledger.book("one", 10)
    ledger.finish("one", usage, False)
    out = ledger.summary()
    assert out["held"] == 200 and out["unknown"] == 1 and out["estimated"] == 0
    assert out["tokens"] == (total or 0) and out["failures"] == 1


def test_currencies_and_history(tmp_path):
    ledger = cost.Ledger(tmp_path, PRICE)
    ledger.book("first", 10)
    ledger.finish("first", USE, True)
    ledger.finish("first", None, False)
    ledger = cost.Ledger(tmp_path, {**PRICE, "out_rate": 8000000})
    ledger.book("second", 10)
    ledger.finish("second", USE, False)
    row = ledger.summary()
    assert row["estimated"] == 220 and row["tokens"] == 50 and row["failures"] == 1
    assert row["held"] == 0 and row["calls"] == 2
    with pytest.raises(ValueError):
        cost.Ledger(tmp_path, {**PRICE, "currency": "USD"})


def test_month_boundary(tmp_path, monkeypatch):
    ledger = cost.Ledger(tmp_path, PRICE)
    monkeypatch.setattr(cost, "now", lambda: datetime(2026, 1, 31, 15, 59, tzinfo=timezone.utc))
    ledger.book("before", 1)
    assert ledger.summary()["day"] == "2026-01-31"
    with pytest.raises(Problem):
        ledger.book("excess", 1)
    monkeypatch.setattr(cost, "now", lambda: datetime(2026, 1, 31, 16, 0, tzinfo=timezone.utc))
    ledger.finish("before", USE, True)
    assert ledger.summary()["day"] == "2026-02-01" and ledger.summary()["calls"] == 0
    ledger.book("next", 1)


def test_unpriced(tmp_path):
    ledger = cost.Ledger(tmp_path)
    ledger.book("first", 10)
    ledger.finish("first", USE, True)
    assert ledger.summary()["estimated"] is None and ledger.summary()["tokens"] == 25
    assert cost.Ledger(tmp_path, PRICE).summary()["blocked"]


def test_overrun_and_guard(tmp_path):
    ledger = cost.Ledger(tmp_path, PRICE)
    ledger.book("one", 10)
    with pytest.raises(Problem):
        ledger.book("one", 10)
    ledger.finish("one", dict(prompt_tokens=0, completion_tokens=51, total_tokens=51), True)
    assert ledger.summary()["blocked"]
    with pytest.raises(Problem):
        ledger.book("two", 10)


def test_interrupted(tmp_path):
    ledger = cost.Ledger(tmp_path, PRICE)
    for i in range(4):
        ledger.book(str(i), 10)
    assert ledger.summary()["warning"] and not ledger.summary()["blocked"]
    ledger = cost.Ledger(tmp_path, PRICE)
    before = ledger.summary()
    assert before["failures"] == 4 and before["held"] == 800 and before["pending"] == 0
    ledger.book("last", 10)
    assert ledger.summary()["blocked"]


@pytest.mark.parametrize("limit", [1, 3, 10])
def test_concurrency(tmp_path, limit):
    ledger = cost.Ledger(tmp_path, PRICE)

    def reserve(i):
        try:
            ledger.book(str(i), limit)
            return 1
        except Problem:
            return 0

    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(reserve, range(12))) == min(limit, 5)
    assert ledger.summary()["held"] == 200 * min(limit, 5)


@pytest.mark.parametrize(
    "role", ["SUPERVISOR", "ADMIN", "PACKER", "RECEIVER", "RISK", "SERVICE", "AUDITOR"]
)
def test_no_backup(role):
    from pilot.account_roles import BUILTIN

    user = dict(roles=[role], permissions=BUILTIN[role][1])
    with pytest.raises(Problem):
        operations(None, request("/hosting/state"), user, {"action": "backup"})


def test_readiness_only_via_loopback():
    site = Site(CFG, GUARD)
    assert not site.accepts(request("/readyz", "GET"))
    assert site.accepts(request("/readyz", "GET", {"x-ship-ip": "127.0.0.1"}))
    assert not site.accepts(request("/readyz", "POST", {"x-ship-ip": "127.0.0.1"}))


def test_nginx_challenge():
    from tools.hostproxy import render

    chunk = render(HOST, False)
    assert "acme-challenge/" in chunk and "return 404;" in chunk
    assert "proxy_pass" not in chunk and "443" not in chunk and "default_server" not in chunk


def test_nginx_https():
    from tools.hostproxy import render

    chunk = render(HOST, True)
    assert "return 301 https://" + HOST + "$request_uri;" in chunk
    assert "listen 443 ssl;" in chunk and "default_server" not in chunk
    assert "ssl_certificate /etc/letsencrypt/live/" + HOST + "/fullchain.pem;" in chunk
    assert "proxy_set_header X-Ship-IP $remote_addr;" in chunk
    assert "include /etc/shippilot/upstream.inc;" in chunk and GUARD not in chunk
    assert "limit_req zone=ship_login" in chunk and "client_max_body_size 12m;" in chunk
    assert chunk.count("proxy_pass http://127.0.0.1:17651;") == chunk.count("proxy_pass") == 3


@pytest.mark.parametrize(
    "snippet",
    [
        "User=shippilot",
        "Restart=on-failure",
        "ProtectSystem=strict",
        "NoNewPrivileges=true",
        "UMask=0077",
        "LoadCredential=astra:/etc/shippilot/astra",
        "LoadCredential=guard:/etc/shippilot/guard",
    ],
)
def test_service(snippet):
    from pathlib import Path

    unit = Path("deploy/hosting/shippilot.service").read_text("utf8")
    assert snippet in unit.splitlines() and "gugaapi" not in unit


def test_repeat_process_lock(tmp_path):
    from pilot.persist_service import locked

    with locked(tmp_path), pytest.raises(RuntimeError):
        with locked(tmp_path):
            pytest.fail("concurrent lock")
    with locked(tmp_path):
        pass


@pytest.mark.parametrize(
    "filename,mode,owner,ok",
    [
        ("/run/credentials/shippilot.service/guard", 0o440, 0, True),
        ("/run/credentials/shippilot.service/astra", 0o400, 109, True),
        ("/run/credentials/shippilot.service/astra", 0o444, 0, False),
        ("/run/credentials/shippilot.service/guard", 0o460, 0, False),
        ("/run/credentials/shippilot.service/guard", 0o440, 110, False),
        ("/run/credentials/other.service/astra", 0o440, 0, False),
        ("/run/credentials/shippilot.service/other", 0o440, 0, False),
        ("/etc/shippilot/astra", 0o640, 0, False),
        ("/etc/shippilot/astra", 0o600, 0, True),
    ],
)
def test_secret_modes(filename, mode, owner, ok):
    from pathlib import Path
    from types import SimpleNamespace

    from pilot.hosted import secret_mode

    assert secret_mode(Path(filename), SimpleNamespace(st_uid=owner, st_mode=mode), 109) is ok

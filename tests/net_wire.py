"""TLS, one-device enrollment and a minimal cross-process round trip."""

import json
import secrets
from pathlib import Path
from uuid import uuid4

import pytest

from core.common import Problem
from pilot import net_hub as hub
from pilot import net_wire as wire
from pilot.net_server import check
from tests.hub_process import local, process


def beat(seq=1):
    return dict(seq=seq, health="OK", pending=0, event=None)


def test_enroll_lost_then_recovered(tmp_path, monkeypatch):
    center, home, out = tmp_path / "center", tmp_path / "station", tmp_path / "enroll.json"
    local(center)
    hub.issue(center, "ST-03", out)
    original = wire._call

    def lose(*args):
        original(*args)
        raise Problem(503, "NET_OFFLINE")

    with process("server", center):
        monkeypatch.setattr(wire, "_call", lose)
        with pytest.raises(Problem, match="NET_OFFLINE"):
            wire.enroll(home, out)
        monkeypatch.setattr(wire, "_call", original)
        identity = wire.enroll(home, out)
        assert identity == wire.identity(home)
        with pytest.raises(Problem, match="NET_BOUND"):
            wire.enroll(tmp_path / "second", out)
        result = wire.exchange(home, beat())
        assert result["job"] is None and result["seq"] == 1
        assert wire.exchange(home, beat()) == result
        with process("node", _another(center, tmp_path)) as other:
            assert other("status")["station"] == "ST-04"
        hub.revoke(center, "ST-03", identity["device"])
        with pytest.raises(Problem, match="NET_AUTH"):
            wire.exchange(home, beat(2))


def _another(center, folder):
    out = folder / "second.json"
    home = folder / "alternate"
    hub.issue(center, "ST-04", out)
    wire.enroll(home, out)
    return home


def invite(home, folder):
    out = folder / "st03.invite"
    hub.issue(home, "ST-03", out)
    return wire.load(out)


@pytest.fixture
def center(tmp_path):
    home = tmp_path / "central"
    local(home)
    return home


def register(home, ticket, station="ST-03"):
    node = dict(station=station, device=uuid4().hex, token=secrets.token_hex(32))
    assert hub.remote(home, "/v1/enroll", ticket, node) == dict(station=station, device=node["device"])
    return node


@pytest.mark.parametrize(
    ("host", "port"),
    [
        ("127.0.0.1", 8743),
        ("127.0.0.42", 1066),
        ("172.16.12.1", 3579),
        ("172.31.5.7", 65535),
        ("192.168.2.253", 4430),
        ("10.8.12.4", 1024),
    ],
)
def test_private_ipv4(host, port):
    assert str(wire.address(host, port)) == host


@pytest.mark.parametrize(
    ("host", "port"),
    [
        ("0.0.0.0", 8743),
        ("::", 8743),
        ("localhost", 8743),
        ("172.32.0.1", 8743),
        ("127.0.0.1", 22),
        ("169.254.2.1", 8743),
        ("198.51.100.19", 8743),
        (None, 8743),
        ("10.1.1.1", 65536),
        ("127.0.0.1", True),
        ("127.0.0.1", "8743"),
        ("127.0.0.01", 9000),
    ],
)
def test_address_checks(host, port):
    with pytest.raises(Problem, match="NET_ADDRESS"):
        wire.address(host, port)


def test_init_requires_separate_empty_path(tmp_path, center):
    with pytest.raises(Problem, match="NET_DIRECTORY"):
        local(center)
    with pytest.raises(Problem, match="NET_DIRECTORY"):
        local(Path("relative"))
    with pytest.raises(Problem, match="NET_DIRECTORY"):
        local(tmp_path / "bad" / ".." / "center")
    assert check(center)["simulated"]
    assert len(hub.board(center)["stations"]) == 4
    with pytest.raises(Problem, match="NET_BUNDLE"):
        hub.issue(center, "ST-03", center / "file")
    assert not (center / "file").exists()


def test_validate_certificate_and_config(center, tmp_path):
    other = local(tmp_path / "other")
    before = check(center)
    (center / "server.pem").write_bytes(other["certificate"].encode())
    with pytest.raises(Problem, match="NET_CERT"):
        check(center)
    before["certificate"] = other["certificate"]
    with pytest.raises(Problem, match="NET_CONFIG"):
        wire.endpoint(hub.profile(center) | before)


def test_remote_identity_and_reissue(center, tmp_path):
    first = invite(center, tmp_path)
    second = tmp_path / "second"
    hub.issue(center, "ST-03", second)
    with pytest.raises(Problem, match="NET_AUTH"):
        register(center, first["ticket"])
    credential = wire.load(second)["ticket"]
    node = register(center, credential)
    with pytest.raises(Problem, match="NET_BOUND"):
        hub.issue(center, "ST-03", tmp_path / "new")
    with pytest.raises(Problem, match="NET_BINDING_CHANGED"):
        hub.revoke(center, "ST-03", "PENDING")
    with pytest.raises(Problem, match="NET_BINDING_CHANGED"):
        hub.revoke(center, "ST-03", uuid4().hex)
    hub.revoke(center, "ST-03", node["device"])
    with pytest.raises(Problem, match="NET_AUTH"):
        hub.remote(center, "/v1/enroll", credential, node)
    hub.issue(center, "ST-03", tmp_path / "third")
    hub.revoke(center, "ST-03", "PENDING")
    with pytest.raises(Problem, match="NET_AUTH"):
        register(center, wire.load(tmp_path / "third")["ticket"])


def test_expired_at_exact_deadline(center, tmp_path, monkeypatch):
    cfg = invite(center, tmp_path)
    monkeypatch.setattr(hub, "seconds", lambda: cfg["expires"])
    with pytest.raises(Problem, match="NET_EXPIRED"):
        register(center, cfg["ticket"])


def test_device_separation_and_secret_storage(center, tmp_path):
    cfg = invite(center, tmp_path)
    token = cfg["ticket"]
    with pytest.raises(Problem, match="NET_AUTH"):
        register(center, token, "RC-02")
    node = register(center, token)
    pair = dict(station="ST-03", device=node["device"], data=beat())
    for k, v in (("device", uuid4().hex), ("station", "RC-02")):
        with pytest.raises(Problem, match="NET_AUTH"):
            hub.remote(center, "/v1/sync", node["token"], pair | {k: v})
    for invalid in (token, "", node["token"] + "a", secrets.token_hex(32)):
        with pytest.raises(Problem, match="NET_AUTH"):
            hub.remote(center, "/v1/sync", invalid, pair)
    with pytest.raises(Problem, match="FIELDS"):
        hub.remote(center, "/v1/sync", node["token"], dict(pair, warehouse="WH2"))
    with hub.transaction(center) as c:
        text = " ".join(c.iterdump()) + json.dumps(hub.store.state(c, hub.seconds()))
    assert node["token"] not in text and token not in text


def test_one_of_two_concurrent_enrollments(center, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    cfg = invite(center, tmp_path)

    def submit():
        try:
            return register(center, cfg["ticket"])["device"]
        except Problem as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: submit(), range(2)))
    assert outcomes.count("NET_BOUND") == 1
    assert hub.board(center)["stations"][0]["device"] in outcomes


def test_authenticated_station_routes_and_tls_pin(center, tmp_path):
    bundle = invite(center, tmp_path)
    other = local(tmp_path / "second")
    with process("server", center):
        wrong = bundle | {k: other[k] for k in ("certificate", "fingerprint")}
        with pytest.raises(Problem, match="NET_TLS"):
            wire._call(wrong, "/v1/enroll", bundle["ticket"], {})
        for path in ("/lab/state", "/network/actions", "/identity/login", "/v1/enroll?a=1", "/v1/state"):
            with pytest.raises(Problem, match="NET_ROUTE"):
                wire._call(bundle, path, bundle["ticket"], {})
        with pytest.raises(Problem, match="NET_SIZE"):
            wire._call(bundle, "/v1/enroll", bundle["ticket"], {"extra": "a" * wire.MAX_BYTES})
        assert not hub.board(center)["stations"][0]["device"]
        with pytest.raises(Problem, match="FIELDS"):
            wire._call(bundle, "/v1/enroll", bundle["ticket"], {})
    with pytest.raises(Problem, match="NET_OFFLINE"):
        wire._call(bundle, "/v1/enroll", bundle["ticket"], {})


def test_gateway_disabled_and_protected(center):
    from types import SimpleNamespace

    principal = {"username": "supervisor", "permissions": ["manage"]}
    get = SimpleNamespace(method="GET", query_params={}, url=SimpleNamespace(path="/network/state"))
    post = SimpleNamespace(method="POST", query_params={}, url=SimpleNamespace(path="/network/actions"))
    repo = SimpleNamespace(env=SimpleNamespace(), data={"protection": {"reason": "maintenance"}})
    assert hub.handle(repo, get, principal, {}) == {"enabled": False}
    with pytest.raises(Problem, match="NET_DISABLED"):
        hub.handle(repo, post, principal, {})
    repo.network_home = center
    assert not hub.handle(repo, get, principal, {})["writable"]
    with pytest.raises(Problem, match="NET_PROTECTED"):
        hub.handle(repo, post, principal, {})
    with pytest.raises(Problem, match="ACCESS_DENIED"):
        hub.handle(repo, get, {"permissions": []}, {})
    repo.network_home = center / "missing"
    with pytest.raises(Problem, match="NET_DATABASE"):
        hub.handle(repo, get, principal, {})


@pytest.mark.parametrize("case", ["vanished", "reopened", "unlinked", "reparse", "multiple"])
def test_sqlite_sidecar_lifetime(center, monkeypatch, case):
    import stat
    from types import SimpleNamespace

    path = center / (hub.DB + "-shm")
    original = Path.lstat
    calls = []

    def inspect(leaf):
        if leaf != path:
            return original(leaf)
        calls.append(leaf)
        if case == "vanished" and len(calls) > 1:
            raise FileNotFoundError
        links = {"reparse": 1, "multiple": 2, "reopened": int(len(calls) > 1)}.get(case, 0)
        return SimpleNamespace(
            st_mode=stat.S_IFREG,
            st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT if case == "reparse" else 0,
            st_nlink=links,
        )

    monkeypatch.setattr(Path, "lstat", inspect)
    if case in ("vanished", "reopened"):
        assert len(hub.board(center)["stations"]) == 4
        assert len(calls) == 2
    else:
        with pytest.raises(Problem, match="NET_DIRECTORY"):
            hub.board(center)
        assert len(calls) == (5 if case == "unlinked" else 1)


def test_sqlite_sidecar_hardlink(center, tmp_path):
    target = tmp_path / "independent"
    target.write_bytes(b"unchanged")
    (center / (hub.DB + "-wal")).hardlink_to(target)
    with pytest.raises(Problem, match="NET_DIRECTORY"):
        hub.board(center)
    assert target.read_bytes() == b"unchanged"


def test_route_with_delayed_request_body(center, tmp_path, monkeypatch):
    import time

    cls = wire.http.client.HTTPSConnection
    send = cls.send
    delays = []

    def spaced(connection, body):
        if body == b"{}":
            delays.append(True)
            time.sleep(0.02)
        return send(connection, body)

    monkeypatch.setattr(cls, "send", spaced)
    bundle = invite(center, tmp_path)
    with process("server", center):
        with pytest.raises(Problem, match="NET_ROUTE"):
            wire._call(bundle, "/v1/state", bundle["ticket"], {})
    assert delays == [True]


@pytest.mark.parametrize("case", ["truncated", "malformed"])
def test_station_response_integrity(center, tmp_path, monkeypatch, case):
    cls = wire.http.client.HTTPResponse
    read = cls.read

    def damaged(response, amount):
        body = read(response, amount)
        assert len(body) > 1
        return body[:-1] if case == "truncated" else b"!" * len(body)

    monkeypatch.setattr(cls, "read", damaged)
    bundle = invite(center, tmp_path)
    with process("server", center):
        with pytest.raises(Problem, match="NET_OFFLINE" if case == "truncated" else "NET_RESPONSE"):
            wire._call(bundle, "/v1/enroll", bundle["ticket"], {})
    assert not hub.board(center)["stations"][0]["device"]

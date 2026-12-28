"""Bounded WH1 client transport. No ambient proxy, cookie, redirect or system CA trust."""

import http.client
import ipaddress
import re
import secrets
import ssl
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from core.common import Problem, decode, require
from pilot.persist_archive import atomic, encode
from pilot.persist_service import locked

STATIONS = ("ST-03", "ST-04", "RC-02", "RC-03")
VERSION = "ship-net/1"
MAX_BYTES = 16384
ORIGINAL = "/v1/original"
ROUTES = ("/v1/enroll", "/v1/sync", "/v1/block", ORIGINAL)


def request_limit(route):
    # Only the raw capture route carries 256 KiB fragments encoded as base64.
    return 384 * 1024 if route == ORIGINAL else MAX_BYTES


PRIVATE = tuple(
    ipaddress.ip_network(s) for s in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


def address(host, port):
    try:
        ip = ipaddress.IPv4Address(host)
    except ValueError as exc:
        raise Problem(422, "NET_ADDRESS") from exc
    require(
        isinstance(host, str)
        and str(ip) == host
        and any(ip in net for net in PRIVATE)
        and type(port) is int
        and 1024 <= port <= 65535,
        422,
        "NET_ADDRESS",
    )
    return ip


def private_path(path):
    require(
        isinstance(path, Path)
        and path.is_absolute()
        and path != path.parent
        and not path.drive.startswith("\\")
        and ".." not in path.parts
        and all(":" not in k and not k.endswith((" ", ".")) for k in path.parts[1:]),
        422,
        "NET_DIRECTORY",
    )
    for parent in (*path.parents, path):
        require(not parent.is_symlink() and not parent.is_junction(), 422, "NET_DIRECTORY")
    require(not path.resolve().drive.startswith("\\"), 422, "NET_DIRECTORY")
    if path.is_file():
        require(path.stat().st_nlink == 1, 422, "NET_DIRECTORY")
    return path


def hexkey(value, length=64):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]+", value) is not None and len(value) == length


def load(path):
    private_path(path)
    require(path.is_file() and path.stat().st_size <= MAX_BYTES, 422, "NET_CONFIG")
    value = decode(path.read_bytes())
    require(isinstance(value, dict), 422, "NET_CONFIG")
    return value


def endpoint(row):
    require(row.get("version") == VERSION and row.get("warehouse") == "WH1", 422, "NET_CONFIG")
    address(row.get("host"), row.get("port"))
    require(isinstance(row.get("certificate"), str) and hexkey(row.get("fingerprint")), 422, "NET_CONFIG")
    try:
        der = ssl.PEM_cert_to_DER_cert(row["certificate"])
    except (ValueError, UnicodeError) as exc:
        raise Problem(422, "NET_CONFIG") from exc
    require(sha256(der).hexdigest() == row["fingerprint"], 422, "NET_CONFIG")


def _call(config, route, credential, data):
    endpoint(config)
    body = encode(data)
    require(len(body) <= request_limit(route), 413, "NET_SIZE")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    conn = http.client.HTTPSConnection(
        config["host"], config["port"], timeout=60 if route == ORIGINAL else 5, context=ctx
    )
    try:
        ctx.load_verify_locations(cadata=config["certificate"])
        conn.connect()
        sock = conn.sock
        require(
            isinstance(sock, ssl.SSLSocket)
            and sha256(sock.getpeercert(binary_form=True) or b"").hexdigest() == config["fingerprint"],
            403,
            "NET_TLS",
        )
        conn.request(
            "POST",
            route,
            body,
            {
                "Content-Type": "application/json",
                "Authorization": "Bearer " + credential,
                "Connection": "close",
            },
        )
        response = conn.getresponse()
        if response.status >= 500:
            raise Problem(503, "NET_OFFLINE")
        expected = response.length
        require(expected is not None and 0 < expected <= MAX_BYTES, 502, "NET_RESPONSE")
        raw = response.read(MAX_BYTES + 1)
        # A dropped response can be retried with the same persisted request.
        require(len(raw) == expected, 503, "NET_OFFLINE")
        try:
            result = decode(raw)
        except Problem as exc:
            raise Problem(502, "NET_RESPONSE") from exc
        require(isinstance(result, dict), 502, "NET_RESPONSE")
        if response.status != 200:
            code = result.get("code", "")
            require(isinstance(code, str) and re.fullmatch("[A-Z_]{1,48}", code), 502, "NET_RESPONSE")
            raise Problem(response.status, code)
        return result
    except ssl.SSLCertVerificationError as exc:
        raise Problem(403, "NET_TLS") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise Problem(503, "NET_OFFLINE") from exc
    finally:
        conn.close()


def _check(row):
    endpoint(row)
    require(
        row.get("station") in STATIONS and hexkey(row.get("device"), 32) and hexkey(row.get("token")),
        422,
        "NET_CONFIG",
    )
    return dict(station=row["station"], device=row["device"])


def identity(home: Path):
    return _check(load(home / "access.json"))


def enroll(home: Path, bundle: Path):
    """Persist the proposed identity before sending anything. Retrying never makes a new identity."""
    private_path(home)
    invitation = load(bundle)
    endpoint(invitation)
    require(
        set(invitation)
        == {
            "version",
            "warehouse",
            "certificate",
            "fingerprint",
            "host",
            "port",
            "station",
            "expires",
            "ticket",
        }
        and invitation["station"] in STATIONS
        and type(invitation["expires"]) is int
        and hexkey(invitation["ticket"]),
        422,
        "NET_CONFIG",
    )
    access = home / "access.json"
    pending = home / "enrolling.json"
    private_path(home / "identity.lock")
    with locked(home):
        require(not access.exists(), 409, "NET_BOUND")
        require(
            all(p.name in {"identity.lock", "enrolling.json"} for p in home.iterdir()), 409, "NET_DIRECTORY"
        )
        pin = sha256(encode(invitation)).hexdigest()
        if pending.exists():
            row = load(pending)
            require(row.get("invitation") == pin, 409, "NET_INVITATION")
        else:
            row = {k: v for k, v in invitation.items() if k not in ("ticket", "expires")}
            row.update(device=uuid4().hex, token=secrets.token_hex(32), invitation=pin)
            atomic(pending, encode(row))
        pair = _check(row)
        require(
            all(row.get(k) == v for k, v in invitation.items() if k not in ("ticket", "expires")),
            409,
            "NET_INVITATION",
        )
        result = _call(row, "/v1/enroll", invitation["ticket"], dict(**pair, token=row["token"]))
        require(result == pair, 502, "NET_RESPONSE")
        pending.rename(access)
        return pair


def exchange(home: Path, data: dict):
    row = load(home / "access.json")
    pair = _check(row)
    event = data.get("event")
    if isinstance(event, dict) and event.get("op") == "finish":
        from pilot.net_media import send

        send(home, row, pair, event)
    result = _call(row, "/v1/sync", row["token"], dict(**pair, data=data))
    require(
        all(result.get(k) == v for k, v in pair.items()) and result.get("simulated") is True,
        502,
        "NET_RESPONSE",
    )
    return result

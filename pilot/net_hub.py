"""Central WH1 store. The remote listener cannot create tickets, revoke devices or act as a supervisor."""

import secrets
import sqlite3
import stat
import time
from contextlib import closing, contextmanager
from datetime import timedelta
from hashlib import sha256

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from core.common import Problem, now, require
from pilot import net_media as media
from pilot import net_store as store
from pilot import net_wire as wire
from pilot.persist_archive import atomic, encode
from pilot.persist_service import locked

PORT = 8743
DB = "network.sqlite3"
TTL = 600


def seconds():
    return int(time.time())


def fingerprint(secret):
    return sha256(secret.encode("ascii")).hexdigest()


def create_cert(ip):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ShipPilot WH1 test hub")])
    stamp = now()
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(private.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(stamp - timedelta(minutes=5))
        .not_valid_after(stamp + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip)]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(private, hashes.SHA256())
    )
    return (
        private.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()),
        cert.public_bytes(ser.Encoding.PEM),
        cert.fingerprint(hashes.SHA256()).hex(),
    )


def profile(home):
    row = wire.load(home / "endpoint.json")
    wire.endpoint(row)
    require(
        set(row) == {"version", "host", "port", "warehouse", "certificate", "fingerprint"},
        422,
        "NET_CONFIG",
    )
    return row


def _check_sidecars(db):
    # The database and its parents have already passed private_path. SQLite unlinks
    # these siblings on last close. Never resolve or follow a transient leaf.
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = db.with_name(db.name + suffix)
        for attempt in range(5):
            try:
                info = sidecar.lstat()
            except FileNotFoundError:
                break
            except PermissionError:
                if attempt == 4:
                    raise
            else:
                require(
                    stat.S_ISREG(info.st_mode)
                    and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    and info.st_nlink in (0, 1),
                    422,
                    "NET_DIRECTORY",
                )
                if info.st_nlink == 1:
                    break
                # Windows may report zero links while the last handle is closing.
                require(attempt < 4, 422, "NET_DIRECTORY")
            time.sleep(0.002 * (attempt + 1))


@contextmanager
def transaction(home, *, fresh=False, read_only=False):
    db = wire.private_path(home / DB)
    _check_sidecars(db)
    if not fresh:
        require(db.is_file(), 503, "NET_DATABASE")
    uri = db.as_uri() + ("?mode=rwc" if fresh else "?mode=ro" if read_only else "?mode=rw")
    with closing(sqlite3.connect(uri, uri=True, timeout=4, isolation_level=None)) as c:
        c.row_factory = sqlite3.Row
        c.execute("pragma foreign_keys=on")
        c.execute("pragma synchronous=full")
        if fresh:
            c.execute("pragma journal_mode=wal")
        c.execute("begin" if read_only else "begin immediate")
        if not fresh:
            from pilot.dr_archive import guard

            marker = home / "rotate.pending"
            require(not marker.exists() and not marker.is_symlink(), 409, "NET_ROTATING")
            guard(home, c)
            row = c.execute("select version,fingerprint from hub_meta").fetchone()
            cfg = profile(home)
            require(row and tuple(row) == (wire.VERSION, cfg["fingerprint"]), 503, "NET_DATABASE")
        try:
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise


def initialize(home, host="127.0.0.1", port=PORT):
    ip = wire.address(host, port)
    wire.private_path(home)
    require(not home.exists() or (home.is_dir() and not any(home.iterdir())), 409, "NET_DIRECTORY")
    wire.private_path(home / "identity.lock")
    with locked(home):
        require(all(k.name == "identity.lock" for k in home.iterdir()), 409, "NET_DIRECTORY")
        key, cert, pin = create_cert(ip)
        row = dict(
            version=wire.VERSION,
            warehouse="WH1",
            host=host,
            port=port,
            certificate=cert.decode("ascii"),
            fingerprint=pin,
        )
        with transaction(home, fresh=True) as c:
            c.execute("create table hub_meta(version text not null,fingerprint text not null)")
            c.execute("insert into hub_meta values(?,?)", (wire.VERSION, pin))
            c.execute("""create table hub_bind(station text primary key, ticket text unique,
                      expires integer not null, device text unique, secret text unique)""")
            c.execute("""create table hub_log(at integer not null, operation text not null,
                      station text not null, device text not null)""")
            store.init(c)
            media.init(c)
        atomic(home / "server.key", key)
        atomic(home / "server.pem", cert)
        atomic(home / "endpoint.json", encode(row))
    return row


def issue(home, station, out):
    require(station in wire.STATIONS, 422, "NET_STATION")
    wire.private_path(out)
    require(out.parent.is_dir() and not out.is_relative_to(home) and not out.exists(), 409, "NET_BUNDLE")
    ticket = secrets.token_hex(32)
    with transaction(home) as c:
        stamp = seconds()
        valid = stamp + TTL
        row = c.execute("select * from hub_bind where station=?", (station,)).fetchone()
        require(row is None or not row["device"], 409, "NET_BOUND")
        c.execute(
            "insert or replace into hub_bind(station,ticket,expires) values(?,?,?)",
            (station, fingerprint(ticket), valid),
        )
        c.execute("insert into hub_log values(?,?,?,?)", (stamp, "issue", station, ""))
        bundle = dict(**profile(home), station=station, ticket=ticket, expires=valid)
        with out.open("xb") as stream:
            stream.write(encode(bundle))
    return valid


def revoke(home, station, device):
    require(
        station in wire.STATIONS and (device == "PENDING" or wire.hexkey(device, 32)), 422, "NET_STATION"
    )
    with transaction(home) as c:
        stamp = seconds()
        row = c.execute("select * from hub_bind where station=?", (station,)).fetchone()
        require(row and (row["device"] or "PENDING") == device, 409, "NET_BINDING_CHANGED")
        if row["device"]:
            store.revoke(c, station, stamp)
        c.execute("delete from hub_bind where station=?", (station,))
        c.execute("insert into hub_log values(?,?,?,?)", (stamp, "revoke", station, device))


def remote(home, route, credential, body):
    require(route in wire.ROUTES, 404, "NET_ROUTE")
    require(wire.hexkey(credential), 403, "NET_AUTH")
    enrolling = route == "/v1/enroll"
    require(
        isinstance(body, dict)
        and set(body) == {"station", "device", "token" if enrolling else "data"}
        and body["station"] in wire.STATIONS
        and wire.hexkey(body["device"], 32),
        422,
        "FIELDS",
    )
    station, device = body["station"], body["device"]
    with transaction(home) as c:
        stamp = seconds()
        row = c.execute("select * from hub_bind where station=?", (station,)).fetchone()
        field = "ticket" if enrolling else "secret"
        require(
            row and row[field] and secrets.compare_digest(row[field], fingerprint(credential)),
            403,
            "NET_AUTH",
        )
        if enrolling:
            require(wire.hexkey(body["token"]) and body["token"] != credential, 422, "FIELDS")
            require(stamp < row["expires"], 403, "NET_EXPIRED")
            hashed = fingerprint(body["token"])
            if row["device"]:
                require(
                    row["device"] == device and secrets.compare_digest(row["secret"], hashed),
                    409,
                    "NET_BOUND",
                )
            else:
                require(
                    not c.execute(
                        "select 1 from hub_bind where device=? or secret=?", (device, hashed)
                    ).fetchone(),
                    409,
                    "NET_BOUND",
                )
                c.execute(
                    "update hub_bind set device=?,secret=? where station=?", (device, hashed, station)
                )
                store.bind(c, station, device, stamp)
                c.execute("insert into hub_log values(?,?,?,?)", (stamp, "enroll", station, device))
            return dict(station=station, device=device)
        require(row["device"] == device, 403, "NET_AUTH")
        require(isinstance(body["data"], dict), 422, "FIELDS")
        data = body["data"]
        if route == wire.ORIGINAL:
            from pilot.unified_hub import remote

            return remote(c, station, device, data)
        store.tick(c, stamp)
        if route == "/v1/block":
            return media.append(c, station, device, data)
        store.validate_report(data)
        if data["event"] and data["event"]["op"] == "finish":
            media.commit(c, device, data["event"])
        result = store.sync(c, station, device, data, stamp)
        if data["event"] and data["event"]["op"] == "release":
            media.clear(c, data["event"]["job"], device)
        return result


def verify(c, receipt):
    return media.check(c, store.verify(c, receipt))


def board(home, actor=None, data=None, fixture=False):
    with transaction(home) as c:
        stamp = seconds()
        if fixture:
            for station in wire.STATIONS[:-1]:
                store.fixture_pulse(c, station, stamp)
        store.tick(c, stamp)
        from pilot.dr_runtime import health

        runtime = health(home, stamp)
        if actor is not None:
            result = store.action(c, actor, data, stamp)
            if not result["replayed"]:
                if data["action"] == "assign" and runtime is not None:
                    require(runtime["ready"], 409, "DR_NOT_READY")
                if data["action"] == "review":
                    media.clear(c, data["job"])
        else:
            result = store.state(c, stamp)
        if runtime is not None:
            result["runtime"] = runtime
        return result


def handle(repo, req, user, data):
    require("manage" in user["permissions"], 403, "ACCESS_DENIED")
    read = req.method == "GET" and req.url.path == "/network/state"
    require(
        not req.query_params and (read or (req.method == "POST" and req.url.path == "/network/actions")),
        422,
        "FIELDS",
    )
    home = getattr(repo, "network_home", None)
    if home is None:
        require(read, 409, "NET_DISABLED")
        return {"enabled": False}
    from pilot.fleet import writable

    allowed = writable(repo, now())
    require(read or allowed, 409, "NET_PROTECTED")
    try:
        view = board(
            home, None if read else user["username"], data, getattr(repo, "network_fixture", False)
        )
        view["writable"] = allowed
        return view
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise Problem(503, "NET_DATABASE") from exc


def exercise(home):
    """Offline browser fixture. No network listener or usable device credentials."""
    initialize(home)
    with transaction(home) as c:
        stamp = seconds() - 20
        for i, station in enumerate(wire.STATIONS):
            store.bind(c, station, f"{i + 1:032x}", stamp)
            store.fixture_pulse(c, station, stamp)

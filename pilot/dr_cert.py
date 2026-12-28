"""Offline key renewal with a signed, public transition chain and SQLite commit point."""

import argparse
import os
import sqlite3
import sys
from contextlib import closing, contextmanager
from datetime import timedelta
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID

from core.common import Problem, decode, now, require
from pilot import net_hub as hub
from pilot import net_wire as wire
from pilot.dr_archive import guard
from pilot.persist_archive import atomic, encode
from pilot.persist_service import locked

FORMAT = "ship-tls-rotation/1"
HISTORY = "rotate.history"
PENDING = "rotate.pending"
LIMIT = 4 * 1024 * 1024
ENDPOINT = {"version", "host", "port", "warehouse", "certificate", "fingerprint"}
PSS = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.MAX_LENGTH)


def _read(path, limit=LIMIT):
    wire.private_path(path)
    require(path.is_file() and path.stat().st_size <= limit, 422, "DR_CERT_FILE")
    with path.open("rb") as source:
        data = source.read(limit + 1)
    require(0 < len(data) <= limit, 422, "DR_CERT_FILE")
    return data


def _certificate(row):
    require(isinstance(row, dict) and set(row) == ENDPOINT, 422, "DR_CERT_FORMAT")
    wire.endpoint(row)
    ip = wire.address(row["host"], row["port"])
    try:
        raw = row["certificate"].encode("ascii")
        cert = x509.load_pem_x509_certificate(raw)
        public = cert.public_key()
        require(
            isinstance(public, rsa.RSAPublicKey)
            and public.key_size == 2048
            and raw == cert.public_bytes(ser.Encoding.PEM)
            and cert.fingerprint(hashes.SHA256()).hex() == row["fingerprint"]
            and not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
            and list(cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value)
            == [x509.IPAddress(ip)]
            and list(cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value)
            == [ExtendedKeyUsageOID.SERVER_AUTH],
            422,
            "DR_CERT_FORMAT",
        )
        cert.verify_directly_issued_by(cert)
        return cert
    except (InvalidSignature, UnsupportedAlgorithm, ValueError, TypeError, x509.ExtensionNotFound) as exc:
        raise Problem(422, "DR_CERT_FORMAT") from exc


def _key(profile, raw):
    try:
        key = ser.load_pem_private_key(raw, password=None)
        require(
            isinstance(key, rsa.RSAPrivateKey)
            and key.public_key() == _certificate(profile).public_key()
            and key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()) == raw,
            409,
            "DR_CERT_KEY",
        )
        return key
    except (ValueError, TypeError, UnsupportedAlgorithm) as exc:
        raise Problem(409, "DR_CERT_KEY") from exc


def _message(index, previous, target):
    return encode(dict(format=FORMAT, index=index, previous=previous, target=target))


def _chain(document):
    require(
        isinstance(document, dict)
        and set(document) == {"format", "initial", "steps"}
        and document["format"] == FORMAT
        and isinstance(document["steps"], list)
        and len(document["steps"]) <= 1024,
        422,
        "DR_CERT_FORMAT",
    )
    origin = document["initial"]
    cert = _certificate(origin)
    profiles = [origin]
    pins = {origin["fingerprint"]}
    keys = {cert.public_key().public_numbers().n}
    for index, step in enumerate(document["steps"], 1):
        require(
            isinstance(step, dict)
            and set(step) == {"target", "signature"}
            and wire.hexkey(step["signature"], 512),
            422,
            "DR_CERT_FORMAT",
        )
        target = step["target"]
        following = _certificate(target)
        number = following.public_key().public_numbers().n
        require(
            target["host"] == origin["host"]
            and target["port"] == origin["port"]
            and target["fingerprint"] not in pins
            and number not in keys,
            409,
            "DR_CERT_CHAIN",
        )
        try:
            cert.public_key().verify(
                bytes.fromhex(step["signature"]),
                _message(index, profiles[-1]["fingerprint"], target),
                PSS,
                hashes.SHA256(),
            )
        except InvalidSignature as exc:
            raise Problem(403, "DR_CERT_SIGNATURE") from exc
        profiles.append(target)
        pins.add(target["fingerprint"])
        keys.add(number)
        cert = following
    return profiles


def _summary(profiles, warn_days=30):
    require(type(warn_days) is int and 0 <= warn_days <= 365, 422, "DR_CERT_DAYS")
    active = profiles[-1]
    cert = _certificate(active)
    current = now()
    expires = cert.not_valid_after_utc
    valid = cert.not_valid_before_utc <= current < expires
    return dict(
        fingerprint=active["fingerprint"],
        expires=expires.isoformat(),
        days=(expires - current).days,
        valid=valid,
        warning=not valid or expires - current <= timedelta(days=warn_days),
        generation=len(profiles) - 1,
    )


def _current(home, c):
    profile = hub.profile(home)
    require(
        _read(home / "server.pem", wire.MAX_BYTES) == profile["certificate"].encode("ascii"),
        409,
        "DR_CERT_FORMAT",
    )
    key = _key(profile, _read(home / "server.key", wire.MAX_BYTES))
    history = wire.private_path(home / HISTORY)
    if history.exists():
        document = decode(_read(history))
    else:
        # A restored hub has a fresh root. Older audit rows refer to other pins.
        document = dict(format=FORMAT, initial=profile, steps=[])
    profiles = _chain(document)
    logged = [
        row[0] for row in c.execute("select device from hub_log where operation='rotate' order by rowid")
    ]
    pins = [item["fingerprint"] for item in profiles[1:]]
    require(
        profiles[-1] == profile
        and (logged[-len(pins) :] == pins if pins else profile["fingerprint"] not in logged),
        409,
        "DR_CERT_HISTORY",
    )
    return document, profiles, key


def status(home, warn_days=30):
    with hub.transaction(home) as c:
        _, profiles, _ = _current(home, c)
        return _summary(profiles, warn_days)


@contextmanager
def _exclusive(home):
    require(wire.private_path(home).is_dir(), 409, "NET_DIRECTORY")
    wire.private_path(home / "identity.lock")
    with locked(home):
        yield


def _finish(home):
    # Only recovery reads the DB directly. Normal transactions reject the journal.
    pending = wire.private_path(home / PENDING)
    require(pending.is_file(), 409, "DR_NO_ROTATION")
    require(not wire.private_path(home / "recovery.pending").exists(), 409, "DR_ISOLATED")
    journal = decode(_read(pending))
    require(
        isinstance(journal, dict)
        and set(journal) == {"chain", "key"}
        and isinstance(journal["key"], str)
        and len(journal["key"]) <= wire.MAX_BYTES,
        422,
        "DR_CERT_FORMAT",
    )
    document = journal["chain"]
    profiles = _chain(document)
    require(len(profiles) > 1, 409, "DR_CERT_CHAIN")
    old, new = profiles[-2:]
    key = journal["key"].encode("ascii")
    _key(new, key)
    db = wire.private_path(home / hub.DB)
    hub._check_sidecars(db)
    with closing(sqlite3.connect(db.as_uri() + "?mode=rw", uri=True, timeout=4)) as c:
        c.execute("begin immediate")
        guard(home, c)
        rows = c.execute("select version,fingerprint from hub_meta").fetchall()
        require(
            len(rows) == 1
            and rows[0][0] == wire.VERSION
            and rows[0][1] in {old["fingerprint"], new["fingerprint"]},
            409,
            "NET_DATABASE",
        )
        committed = rows[0][1] == new["fingerprint"]
        if committed:
            # Replaying after any partial replace is safe. No retired private key
            # enters the exported chain and no active file changes before commit.
            for name, data in (
                ("server.key", key),
                ("server.pem", new["certificate"].encode("ascii")),
                (HISTORY, encode(document)),
                ("endpoint.json", encode(new)),
            ):
                atomic(wire.private_path(home / name), data)
        _, active, _ = _current(home, c)
        require(active == (profiles if committed else profiles[:-1]), 409, "DR_CERT_HISTORY")
        pending.unlink()
    return dict(_summary(active), result="committed" if committed else "rolled_back")


def recover(home):
    with _exclusive(home):
        return _finish(home)


def rotate(home, expect):
    with _exclusive(home):
        pending = wire.private_path(home / PENDING)
        require(not pending.exists(), 409, "NET_ROTATING")
        with hub.transaction(home) as c:
            chain, profiles, current_key = _current(home, c)
            old = profiles[-1]
            require(expect == old["fingerprint"], 409, "DR_CERT_CHANGED")
            key, pem, new_pin = hub.create_cert(wire.address(old["host"], old["port"]))
            new = dict(old, certificate=pem.decode("ascii"), fingerprint=new_pin)
            _key(new, key)
            signature = current_key.sign(_message(len(profiles), expect, new), PSS, hashes.SHA256())
            chain["steps"].append(dict(target=new, signature=signature.hex()))
            require(_summary(_chain(chain))["valid"], 409, "DR_CERT_TIME")
            journal = encode(dict(chain=chain, key=key.decode("ascii")))
            require(len(journal) <= LIMIT, 409, "DR_CERT_LIMIT")
            atomic(pending, journal)
            require(
                c.execute("update hub_meta set fingerprint=?", (new_pin,)).rowcount == 1,
                409,
                "NET_DATABASE",
            )
            c.execute("delete from hub_bind where device is null")
            c.execute("update hub_bind set ticket=null,expires=0")
            c.execute("insert into hub_log values(?, 'rotate', 'WH1', ?)", (hub.seconds(), new_pin))
        return _finish(home)


def export(home, out):
    wire.private_path(out)
    require(out.parent.is_dir() and not out.is_relative_to(home) and not out.exists(), 409, "NET_BUNDLE")
    with hub.transaction(home) as c:
        document, profiles, _ = _current(home, c)
        result = _summary(profiles)
        require(result["generation"] and result["valid"], 409, "DR_CERT_UNAVAILABLE")
        with out.open("xb") as target:
            target.write(encode(document))
            target.flush()
            os.fsync(target.fileno())
    return result


def update(home, bundle, expect):
    with _exclusive(home):
        access = home / "access.json"
        identity = wire.identity(home)
        row = wire.load(access)
        profiles = _chain(decode(_read(bundle)))
        info = _summary(profiles)
        require(info["valid"], 409, "DR_CERT_TIME")
        require(info["fingerprint"] == expect, 409, "DR_CERT_CHANGED")
        original = {k: row.get(k) for k in ENDPOINT}
        require(original in profiles[:-1], 409, "DR_CERT_STALE")
        index = profiles.index(original)
        require(
            row.get("tls_root", profiles[0]["fingerprint"]) == profiles[0]["fingerprint"]
            and row.get("tls_generation", index) == index,
            409,
            "DR_CERT_CHAIN",
        )
        updated = dict(
            row, **profiles[-1], tls_root=profiles[0]["fingerprint"], tls_generation=info["generation"]
        )
        payload = encode(updated)
        require(len(payload) <= wire.MAX_BYTES, 409, "NET_SIZE")
        atomic(access, payload)
        return dict(info, **identity)


def main():
    parser = argparse.ArgumentParser(description="WH1 offline TLS maintenance")
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("status", "rotate", "recover", "export", "update"):
        cmd = actions.add_parser(name)
        cmd.add_argument("--home", type=Path, required=True)
        if name == "status":
            cmd.add_argument("--warn-days", type=int, default=30)
        if name in ("rotate", "update"):
            cmd.add_argument("--expect", required=True)
        if name == "export":
            cmd.add_argument("--out", type=Path, required=True)
        if name == "update":
            cmd.add_argument("--bundle", type=Path, required=True)
    args = parser.parse_args()
    try:
        results = {
            "status": lambda: status(args.home, args.warn_days),
            "rotate": lambda: rotate(args.home, args.expect),
            "recover": lambda: recover(args.home),
            "export": lambda: export(args.home, args.out),
            "update": lambda: update(args.home, args.bundle, args.expect),
        }
        print(encode(results[args.action]()).decode("ascii"), flush=True)
        return 0
    except (Problem, OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(exc.code if isinstance(exc, Problem) else "DR_CERT_SETUP", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

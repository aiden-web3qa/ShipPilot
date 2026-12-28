"""Authenticated, portable snapshot records. No live database file is copied."""

import hashlib
import json
import os
import re
import secrets
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path, PurePosixPath
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from core.common import require

BLOCK = 1024 * 1024
FORMAT = "ship-backup-v1"


def atomic(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("." + uuid4().hex + ".part")
    try:
        with tmp.open("xb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def encode(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def seal(key, context, data):
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, data, context.encode())


def unseal(key, context, raw):
    return AESGCM(key).decrypt(raw[:12], raw[12:], context.encode())


def store(path, key, context, value):
    atomic(path, seal(key, context, encode(value)))


def read(path, key, context):
    return json.loads(unseal(key, context, path.read_bytes()))


class Keys:
    """Persistent signers for evidence, separate from short-lived HTTP credentials."""

    def __init__(self, folder, key, fresh):
        self.fresh = fresh
        self.key = key
        self.file = folder / "signers.bin"
        if fresh:
            if self.file.exists():
                raise RuntimeError("EXISTING_SIGNERS")
            from core.common import now, utc

            self.values = {"since": utc(now())}
        else:
            self.values = read(self.file, key, "business-signers")

    def __call__(self, name):
        if name not in self.values:
            if not self.fresh:
                raise RuntimeError("MISSING_SIGNER")
            self.values[name] = secrets.token_hex(32)
            store(self.file, self.key, "business-signers", self.values)
        return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(self.values[name]))

    def legacy(self):
        # Preserve even the synthetic pre-upgrade receipt and its retired public key.
        from datetime import datetime

        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        from phase3.timeproof_legacy import Trust, old_station

        if self.fresh:
            raw, packet, items, ring = old_station()
            self.values["legacy"] = [
                raw.hex(),
                packet,
                items,
                {
                    k: [
                        v.public.public_bytes_raw().hex(),
                        v.start.isoformat(),
                        v.stop.isoformat() if v.stop else None,
                    ]
                    for k, v in ring.items()
                },
            ]
            store(self.file, self.key, "business-signers", self.values)
            return raw, packet, items, ring
        data, packet, items, keys = self.values["legacy"]
        return (
            bytes.fromhex(data),
            packet,
            items,
            {
                k: Trust(
                    Ed25519PublicKey.from_public_bytes(bytes.fromhex(pk)),
                    datetime.fromisoformat(a),
                    datetime.fromisoformat(b) if b else None,
                )
                for k, (pk, a, b) in keys.items()
            },
        )

    def retired(self, row):
        from cryptography import x509

        from phase3.timeproof_tsa import Verifier

        encoded = [bytes(row[k]).hex() for k in ("root_der", "issuer_der", "crl_der")]
        require(encoded in self.values.get("retired", []), 409, "TRUST_ARCHIVE_CHANGED")
        root, issuer, crl = map(bytes.fromhex, encoded)
        return Verifier(
            x509.load_der_x509_certificate(root),
            x509.load_der_x509_certificate(issuer),
            x509.load_der_x509_crl(crl),
        )

    def renew(self):
        from cryptography.hazmat.primitives import serialization as fmt

        from phase3.timeproof_tsa import Simulation

        tsa = Simulation()
        # Publish neither the replacement nor the retirement list until the
        # authenticated archive has been atomically replaced on disk.
        updated = self.values.copy()
        if "tsa" in self.values:
            updated["retired"] = [*self.values.get("retired", []), self.values["tsa"][:3]]
        updated["tsa"] = [
            a.public_bytes(fmt.Encoding.DER).hex() for a in (tsa.root, tsa.signer, tsa.crl)
        ] + [tsa.key.private_bytes(fmt.Encoding.DER, fmt.PrivateFormat.PKCS8, fmt.NoEncryption()).hex()]
        store(self.file, self.key, "business-signers", updated)
        self.values = updated
        return tsa

    def timestamp(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization as fmt
        from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

        from core.common import now
        from phase3.timeproof_tsa import Simulation

        if self.fresh:
            return self.renew()
        root, signer, crl, secret = map(bytes.fromhex, self.values["tsa"])
        tsa = Simulation.__new__(Simulation)
        tsa.root = x509.load_der_x509_certificate(root)
        tsa.signer = x509.load_der_x509_certificate(signer)
        tsa.crl = x509.load_der_x509_crl(crl)
        private = fmt.load_der_private_key(secret, None)
        if not isinstance(private, RSAPrivateKey):
            raise ValueError("TSA_KEY")
        tsa.key = private
        if now() >= tsa.crl.next_update_utc:
            return self.renew()
        return tsa


def snapshot(source, dest, accounts=False):
    dest.parent.mkdir(exist_ok=True, parents=True)
    with (
        closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)) as src,
        closing(sqlite3.connect(dest)) as out,
    ):
        src.backup(out)
        if accounts:
            out.execute("delete from sessions")
            out.commit()
        out.execute("pragma journal_mode=delete")
        require(
            out.execute("pragma integrity_check").fetchall() == [("ok",)]
            and not out.execute("pragma foreign_key_check").fetchone(),
            409,
            "BACKUP_INVALID",
        )


def safe(path):
    require(not path.is_symlink() and not path.is_junction(), 409, "BACKUP_INVALID")


def files(folder):
    safe(folder)
    for item in sorted(folder.iterdir()):
        safe(item)
        if item.is_dir():
            yield from files(item)
        elif item.is_file():
            yield item
        else:
            raise ValueError("UNSAFE_FILE")


def business_sources(env, scratch):
    for item in files(env.root):
        rel = item.relative_to(env.root)
        if item.name.endswith(("-wal", "-shm", "-journal", ".owner")):
            continue
        if item.suffix == ".sqlite3":
            snapshot(item, scratch / rel)
            item = scratch / rel
        yield "business/" + rel.as_posix(), item


def valid_id(ident):
    require(isinstance(ident, str) and re.fullmatch("[0-9a-f]{32}", ident), 422, "BACKUP_MISSING")
    return ident


def hashfile(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def pack(base, key, info, sources):
    ident = valid_id(info["id"])
    folder = base / ident
    if folder.exists():
        raise FileExistsError
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base, prefix=".partial-") as tmp:
        data = Path(tmp) / "sealed"
        data.mkdir()
        listing = []
        size = 0
        for i, (name, p) in enumerate(sources):
            safe(p)
            target = data / str(i)
            digest = hashlib.sha256()
            n = 0
            with p.open("rb") as src, target.open("xb") as out:
                while part := src.read(BLOCK):
                    digest.update(part)
                    out.write(seal(key, f"{FORMAT}/{ident}/{i}/{n}", part))
                    n += len(part)
                out.flush()
                os.fsync(out.fileno())
            listing.append([name, n, digest.hexdigest()])
            size += target.stat().st_size
        store(data / "index", key, FORMAT + ident, dict(info=info, listing=listing))
        size += (data / "index").stat().st_size
        unpack(data, key, ident)
        os.rename(data, folder)
    return size


def unpack(folder, key, ident, target=None):
    valid_id(ident)
    safe(folder)
    safe(folder / "index")
    doc = read(folder / "index", key, FORMAT + ident)
    require(
        doc["info"]["id"] == ident and len(list(folder.iterdir())) == len(doc["listing"]) + 1,
        409,
        "BACKUP_INVALID",
    )
    names = set()
    for i, (name, length, expected) in enumerate(doc["listing"]):
        rel = PurePosixPath(name)
        require(
            name == rel.as_posix()
            and not rel.is_absolute()
            and bool(rel.parts)
            and ".." not in rel.parts
            and not Path(name).is_reserved()
            and all(p.rstrip(" .") == p for p in rel.parts)
            and not any(c in name for c in ("\\", ":", "\0"))
            and name.casefold() not in names
            and length >= 0,
            409,
            "BACKUP_INVALID",
        )
        names.add(name.casefold())
        path = folder / str(i)
        safe(path)
        out = None
        if target is not None:
            dest = target / rel
            require(dest.resolve().is_relative_to(target.resolve()), 409, "BACKUP_INVALID")
            dest.parent.mkdir(parents=True, exist_ok=True)
            out = dest.open("xb")
        digest = hashlib.sha256()
        n = 0
        try:
            with path.open("rb") as src:
                while n < length:
                    size = min(BLOCK, length - n)
                    raw = src.read(size + 28)
                    require(len(raw) == size + 28, 409, "BACKUP_INVALID")
                    buf = unseal(key, f"{FORMAT}/{ident}/{i}/{n}", raw)
                    digest.update(buf)
                    if out:
                        out.write(buf)
                    n += size
                require(not src.read(1) and digest.hexdigest() == expected, 409, "BACKUP_INVALID")
            if out:
                out.flush()
                os.fsync(out.fileno())
        finally:
            if out:
                out.close()
    return doc["info"]

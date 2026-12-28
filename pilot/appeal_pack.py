"""H05. Package only redacted derivatives and pin the two signers independently."""

import argparse
import json
import re
from datetime import datetime
from io import BytesIO
from pathlib import Path
from uuid import uuid4
from zipfile import ZIP_STORED, BadZipFile, ZipFile, ZipInfo

import av
import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from PIL import Image

from core.common import Problem, decode, digest, now, require, utc
from worker.bundle import sha

MIB = 1024 * 1024
MAX_ARCHIVE = 32 * MIB
META_LIMIT = 65536
LAYOUT = {
    "summary.pdf": ("00-summary.pdf", "SUMMARY", "application/pdf"),
    "summary.png": ("00-summary.png", "SUMMARY", "image/png"),
    "ship.png": ("01-shipment/ship.png", "SHIP_WEIGHT", "image/png"),
    "seal.png": ("01-shipment/seal.png", "SHIP_SEAL", "image/png"),
    "return.png": ("02-return/return.png", "RETURN_OPEN", "image/png"),
    "ship.mp4": ("01-shipment/ship.mp4", "SHIP_VIDEO", "video/mp4"),
    "return.mp4": ("02-return/return.mp4", "RETURN_VIDEO", "video/mp4"),
}
# These two entries describe the local recipient only. No live platform has a verified rule.
PROFILES: dict[str, dict] = {
    "SIM": dict(
        label="模拟平台 · 材料包",
        mode="ZIP",
        max_files=7,
        max_bytes=12 * MIB,
        max_total=MAX_ARCHIVE,
        version="SIM-1",
        expires_at="2030-01-01T00:00:00.000Z",
    ),
    "IMAGES": dict(
        label="模拟平台 · 逐图提交",
        mode="IMAGES",
        max_files=4,
        max_bytes=3 * MIB,
        max_total=8 * MIB,
        version="IMAGES-1",
        expires_at="2030-01-01T00:00:00.000Z",
    ),
}
UNVERIFIED = {"TAOBAO": "淘宝", "PDD": "拼多多", "DOUDIAN": "抖店"}
FLAGS = dict(simulation=True, production_open=False, field_signed=False)
FORMAT = "appeal-derivatives/1"
RECEIPT = "appeal-receipt/1"
RESERVED = ("manifest.json", "manifest.sig")
BAD = (
    ValueError,
    KeyError,
    TypeError,
    IndexError,
    AttributeError,
    OverflowError,
    RecursionError,
    InvalidSignature,
)


def profiles():
    current = now()
    result = {}
    for code, item in PROFILES.items():
        active = current < datetime.fromisoformat(item["expires_at"])
        result[code] = dict(**item, allowed=active, reason="" if active else "模拟规则已过期，须重新核实。")
    for code, label in UNVERIFIED.items():
        result[code] = dict(
            label=label,
            mode="BLOCKED",
            allowed=False,
            reason="平台规则未核实，仅可内部预览。",
            version="UNVERIFIED",
            expires_at=None,
            max_files=0,
            max_bytes=0,
            max_total=0,
        )
    return result


def _policy(platform):
    require(isinstance(platform, str) and platform in profiles(), 422, "BAD_PLATFORM")
    require(platform in PROFILES, 409, "RULE_UNVERIFIED")
    policy = profiles()[platform]
    require(policy["allowed"], 409, "RULE_EXPIRED")
    return PROFILES[platform].copy()


def _text(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _scope(platform, reference, revision):
    require(
        isinstance(platform, str)
        and platform in PROFILES
        and _text(reference, r"[0-9A-F]{8}")
        and type(revision) is int
        and 1 <= revision < 2**53,
        422,
        "PACKAGE_INVALID",
    )


def _names(mode, has_return):
    return [
        name
        for name in LAYOUT
        if (mode == "ZIP" or name.endswith(".png")) and (has_return or not name.startswith("return."))
    ]


def _entry(name, raw):
    path, source, mime = LAYOUT[name]
    return dict(name=path, source=source, mime=mime, bytes=len(raw), sha256=sha(raw))


def _png(name, raw):
    # Only RGB stills. Refuse ancillary chunks, EXIF, animation, comments and trailing data.
    pos = 8
    require(raw[:8] == b"\x89PNG\r\n\x1a\n", 422, "ATTACHMENT_INVALID", name)
    while pos < len(raw):
        tag = raw[pos + 4 : pos + 8]
        pos += 12 + int.from_bytes(raw[pos : pos + 4], "big")
        require(
            tag in (b"IHDR", b"IDAT", b"IEND") and (tag != b"IEND" or pos == len(raw)),
            422,
            "ATTACHMENT_INVALID",
            name,
        )
    require(pos == len(raw) and raw[-12:-4] == bytes(4) + b"IEND", 422, "ATTACHMENT_INVALID", name)
    sizes = ((1240, 1754), (992, 1404)) if name == "summary.png" else ((320, 180),)
    with Image.open(BytesIO(raw), formats=["PNG"]) as image:
        require(image.mode == "RGB" and image.size in sizes, 422, "ATTACHMENT_INVALID", name)
        image.verify()


def _video(name, raw):
    # A delivery clip must be re-encoded. In particular, audio, subtitles and user tags are disallowed.
    # PyAV intentionally ignores trailing bytes. Only the four boxes emitted by the fixed
    # simulator encoder are permitted, with an empty padding box and no extra payload.
    end = 0
    for tag in (b"ftyp", b"free", b"mdat", b"moov"):
        size = int.from_bytes(raw[end : end + 4], "big")
        require(
            raw[end + 4 : end + 8] == tag and 8 <= size <= len(raw) - end and (tag != b"free" or size == 8),
            422,
            "ATTACHMENT_INVALID",
            name,
        )
        end += size
    require(end == len(raw), 422, "ATTACHMENT_INVALID", name)
    with av.open(BytesIO(raw), "r", format="mp4") as media:
        require(
            len(media.streams) == len(media.streams.video) == 1
            and set(media.metadata) <= {"major_brand", "minor_version", "compatible_brands", "encoder"}
            and re.fullmatch(r"Lavf[\d.]+", media.metadata.get("encoder", "Lavf0")),
            422,
            "ATTACHMENT_INVALID",
            name,
        )
        stream = media.streams.video[0]
        codec = stream.cctx
        require(
            codec.name == "h264"
            and codec.pix_fmt == "yuv420p"
            and (codec.width, codec.height) == (320, 180)
            and set(stream.metadata) <= {"language", "handler_name"}
            and stream.metadata.get("handler_name", "VideoHandler") == "VideoHandler"
            and stream.metadata.get("language", "und") == "und"
            and 0 < (media.duration or 0) <= 120_000_000
            and 0 < stream.frames <= 1200,
            422,
            "ATTACHMENT_INVALID",
            name,
        )


def _validate(name, raw, files):
    try:
        if name.endswith(".png"):
            _png(name, raw)
        elif name.endswith(".mp4"):
            _video(name, raw)
        else:
            from pilot.appeal_media import pdf

            require(raw == pdf(files["summary.png"]), 422, "ATTACHMENT_INVALID", name)
    except (*BAD, OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise Problem(422, "ATTACHMENT_INVALID", name) from exc


def _limits(policy, entries, total):
    require(
        len(entries) <= policy["max_files"]
        and total <= policy["max_total"]
        and all(0 < row["bytes"] <= policy["max_bytes"] for row in entries),
        422,
        "ATTACHMENT_LIMIT",
    )


def _archive(payload, manifest, signature):
    # A single reproducible, uncompressed ZIP form also excludes platform paths,
    # private extra fields, file timestamps, unlisted records and appended bytes.
    buffer = BytesIO()
    with ZipFile(buffer, "w", compression=ZIP_STORED) as z:
        for name, data in (*payload.items(), (RESERVED[0], manifest), (RESERVED[1], signature)):
            info = ZipInfo(name)
            info.create_system = 0
            z.writestr(info, data)
    return buffer.getvalue()


def _deliver(meta):
    if meta["mode"] == "ZIP":
        return [dict(name="submission.zip", bytes=meta["bytes"], sha256=meta["sha256"])]
    return [{k: row[k] for k in ("name", "bytes", "sha256")} for row in meta["files"]]


def build(files, platform, reference, revision, key):
    policy = _policy(platform)
    _scope(platform, reference, revision)
    require(isinstance(files, dict) and files.keys() <= LAYOUT.keys(), 422, "ATTACHMENT_INVALID")
    has_return = "return.png" in files or "return.mp4" in files
    require(set(files) == set(_names("ZIP", has_return)), 422, "INCOMPLETE_MATERIALS")
    names = _names(policy["mode"], has_return)
    require(all(type(files[n]) is bytes and files[n] for n in names), 422, "ATTACHMENT_INVALID")
    require(all(len(files[n]) <= policy["max_bytes"] for n in names), 422, "ATTACHMENT_LIMIT")
    entries = [_entry(n, files[n]) for n in names]
    _limits(policy, entries, sum(r["bytes"] for r in entries))
    for name in sorted(names, key=lambda n: n.endswith(".pdf")):
        _validate(name, files[name], files)
    public = key.public_key().public_bytes_raw()
    doc = dict(
        format=FORMAT,
        **FLAGS,
        reference=reference,
        revision=revision,
        platform=platform,
        rule=policy,
        public_key=public.hex(),
        files=entries,
    )
    body = rfc8785.dumps(doc)
    raw = _archive({LAYOUT[n][0]: files[n] for n in names}, body, key.sign(body))
    meta = verify(raw, sha(public))
    require_current(meta)
    return raw, meta


def _pinned(public_hex, pin):
    require(_text(public_hex, r"[0-9a-f]{64}"), 409, "UNTRUSTED_KEY")
    public = bytes.fromhex(public_hex)
    require(sha(public) == pin, 409, "UNTRUSTED_KEY")
    return Ed25519PublicKey.from_public_bytes(public)


def _unpack(raw, pin):
    require(type(raw) is bytes and 0 < len(raw) <= MAX_ARCHIVE, 422, "PACKAGE_INVALID")
    with ZipFile(BytesIO(raw)) as z:
        names = z.namelist()
        require(
            len(names) == len(set(names)) <= len(LAYOUT) + 2
            and set(RESERVED) <= set(names)
            and set(names) <= {*RESERVED, *(a[0] for a in LAYOUT.values())}
            and all(
                i.compress_type == ZIP_STORED and i.file_size == i.compress_size and i.flag_bits == 0
                for i in z.infolist()
            )
            and sum(i.file_size for i in z.infolist()) <= MAX_ARCHIVE
            and z.getinfo(RESERVED[0]).file_size <= META_LIMIT
            and z.getinfo(RESERVED[1]).file_size == 64,
            422,
            "PACKAGE_INVALID",
        )
        body, signature = (z.read(n) for n in RESERVED)
        doc = decode(body)
        public = _pinned(doc["public_key"], pin)
        public.verify(signature, body)
        _scope(doc["platform"], doc["reference"], doc["revision"])
        policy = doc["rule"]
        mode = "ZIP" if doc["platform"] == "SIM" else "IMAGES"
        require(
            policy["mode"] == mode
            and set(policy) == set(PROFILES[doc["platform"]])
            and type(policy["version"]) is str
            and _text(policy["version"], r"[\w-]{1,32}")
            and datetime.fromisoformat(policy["expires_at"]).tzinfo is not None
            and all(
                type(policy[k]) is int and 0 < policy[k] <= MAX_ARCHIVE
                for k in ("max_bytes", "max_total", "max_files")
            ),
            422,
            "PACKAGE_INVALID",
        )
        expected = _names(mode, LAYOUT["return.png"][0] in names)
        require(names == [LAYOUT[n][0] for n in expected] + list(RESERVED), 422, "PACKAGE_INVALID")
        payload = {}
        entries = []
        for index, name in enumerate(expected):
            path = LAYOUT[name][0]
            try:
                value = z.read(path)
            except BadZipFile as exc:
                raise Problem(422, "CHANGED_FILE", path) from exc
            entry = _entry(name, value)
            require(doc["files"][index] == entry, 422, "CHANGED_FILE", path)
            payload[path] = value
            entries.append(entry)
    required = dict(
        format=FORMAT,
        **FLAGS,
        reference=doc["reference"],
        revision=doc["revision"],
        platform=doc["platform"],
        rule=policy,
        public_key=doc["public_key"],
        files=entries,
    )
    require(
        rfc8785.dumps(required) == body and _archive(payload, body, signature) == raw,
        422,
        "PACKAGE_INVALID",
    )
    meta = dict(
        **FLAGS,
        reference=doc["reference"],
        revision=doc["revision"],
        platform=doc["platform"],
        version=policy["version"],
        expires_at=policy["expires_at"],
        mode=mode,
        files=entries,
        sha256=sha(raw),
        bytes=len(raw),
        manifest_sha256=sha(body),
        fingerprint=pin,
        rule_sha256=digest(policy),
    )
    meta["deliver"] = _deliver(meta)
    _limits(policy, entries, sum(x["bytes"] for x in meta["deliver"]))
    return meta


def verify(raw, pin):
    """Historical integrity verification. A current delivery additionally requires require_current()."""
    try:
        return _unpack(raw, pin)
    except (*BAD, BadZipFile, RuntimeError, OSError, NotImplementedError, EOFError) as exc:
        raise Problem(422, "PACKAGE_INVALID") from exc


def require_current(meta):
    policy = _policy(meta["platform"])
    require(
        meta["version"] == policy["version"]
        and meta["mode"] == policy["mode"]
        and meta["expires_at"] == policy["expires_at"]
        and meta["rule_sha256"] == digest(policy),
        409,
        "RULE_CHANGED",
    )
    require(meta["deliver"] == _deliver(meta), 409, "PACKAGE_INVALID")
    _limits(policy, meta["files"], sum(x["bytes"] for x in meta["deliver"]))


def _prefix(previous):
    if previous is None or _text(previous, r"ACK-[0-9a-f]{32}"):
        return "SIM-"
    require(_text(previous, r"SIM-[0-9a-f]{32}"), 422, "RECEIPT_INVALID")
    return "ACK-"


def _ack_fields(meta, identifier, when, previous):
    status = "RETRACTED" if _prefix(previous) == "ACK-" else "RECEIVED"
    return dict(
        format=RECEIPT,
        **FLAGS,
        id=identifier,
        received_at=when,
        previous=previous,
        platform=meta["platform"],
        recipient="SIM-" + meta["mode"],
        reference=meta["reference"],
        revision=meta["revision"],
        version=meta["version"],
        manifest_sha256=meta["manifest_sha256"],
        status=status,
        items=[dict(row, status=status) for row in meta["deliver"]],
    )


def receipt(meta, previous, key):
    prefix = _prefix(previous)
    if prefix == "SIM-":
        require_current(meta)
    identifier = prefix + uuid4().hex
    body = _ack_fields(meta, identifier, utc(now()), previous)
    public = key.public_key().public_bytes_raw()
    return dict(
        **body,
        public_key=public.hex(),
        fingerprint=sha(public),
        signature=key.sign(rfc8785.dumps(body)).hex(),
    )


def verify_receipt(packet, meta, pin, previous=None):
    try:
        identifier = packet["id"]
        stamp = packet["received_at"]
        require(
            _text(identifier, _prefix(previous) + r"[0-9a-f]{32}")
            and _text(stamp, r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z")
            and utc(datetime.fromisoformat(stamp)) == stamp,
            409,
            "RECEIPT_INVALID",
        )
        public = _pinned(packet["public_key"], pin)
        expected = _ack_fields(meta, identifier, stamp, previous)
        public.verify(bytes.fromhex(packet["signature"]), rfc8785.dumps(expected))
        full = dict(
            **expected, public_key=packet["public_key"], fingerprint=pin, signature=packet["signature"]
        )
        require(
            _text(packet["signature"], r"[0-9a-f]{128}") and rfc8785.dumps(packet) == rfc8785.dumps(full),
            409,
            "RECEIPT_INVALID",
        )
    except BAD as exc:
        raise Problem(409, "RECEIPT_INVALID") from exc
    return True


def _read(path, limit):
    require(
        not any(p.is_symlink() or p.is_junction() for p in (path, *path.parents))
        and path.is_file()
        and path.stat().st_size <= limit,
        422,
        "FILE_INVALID",
    )
    with path.open("rb") as f:
        data = f.read(limit + 1)
    require(len(data) <= limit, 422, "FILE_INVALID")
    return data


def verify_images(folder, meta):
    require(
        meta["mode"] == "IMAGES"
        and folder.is_dir()
        and not folder.is_symlink()
        and not folder.is_junction(),
        422,
        "FILE_INVALID",
    )
    names = {entry["name"] for entry in meta["deliver"]}
    expected = {LAYOUT[n][0] for n in _names("IMAGES", LAYOUT["return.png"][0] in names)}
    require(names == expected and len(names) == len(meta["deliver"]), 422, "FILE_INVALID")
    allowed = {Path(n).parent.as_posix() for n in names} - {"."}
    for path in folder.rglob("*"):
        require(
            not path.is_symlink()
            and not path.is_junction()
            and path.relative_to(folder).as_posix() in (allowed if path.is_dir() else names),
            422,
            "FILE_INVALID",
        )
    for row in meta["deliver"]:
        name = row["name"]
        raw = _read(folder / name, row["bytes"])
        require(len(raw) == row["bytes"] and sha(raw) == row["sha256"], 422, "CHANGED_FILE", name)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description="Offline verification of H05 simulated deliveries")
    parser.add_argument("package", type=Path)
    parser.add_argument("--key", required=True)
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--receiver-key")
    parser.add_argument("--previous")
    parser.add_argument("--images", type=Path)
    args = parser.parse_args(argv)
    if bool(args.receipt) != bool(args.receiver_key) or (args.previous is not None and not args.receipt):
        parser.error("receipt verification needs --receipt and --receiver-key")
    try:
        meta = verify(_read(args.package, MAX_ARCHIVE), args.key)
        if args.images:
            verify_images(args.images, meta)
        if args.receipt:
            packet = decode(_read(args.receipt, META_LIMIT))
            verify_receipt(packet, meta, args.receiver_key, args.previous)
    except (Problem, OSError, ValueError) as exc:
        print(
            "FAIL",
            exc.code if isinstance(exc, Problem) else "READ_ERROR",
            getattr(exc, "field", None) or "",
        )
        return 1
    print(
        json.dumps(
            dict(
                simulation=True,
                production_open=False,
                verified=True,
                sha256=meta["sha256"],
                files=len(meta["files"]),
                images_checked=bool(args.images),
                receipt_checked=bool(args.receipt),
            )
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

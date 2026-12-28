"""H05: verify actual delivery bytes, itemized receipts and independent local CLI."""

import json
import os
from copy import deepcopy
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from PIL import Image, PngImagePlugin

from core.common import Problem
from pilot import appeal_media as media
from pilot import appeal_pack as pack
from worker.bundle import sha

REF = "AB12C3D4"


@pytest.fixture(scope="module")
def keys():
    return Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()


def pin(key):
    return sha(key.public_key().public_bytes_raw())


@pytest.fixture(scope="module")
def sources():
    return {s: media.demo_video(s) for s in ("ship", "return")}


@pytest.fixture(scope="module")
def files(sources):
    cases = {}
    for refund in (False, True):
        spec = dict(
            ship_g=2000,
            return_g=None if refund else 1950,
            refund_only=refund,
            comparable=not refund,
            positions=[10, 85, 52],
            mask="STANDARD",
            mark="SHIP",
            x=13,
            y=40,
            note="WEIGHT",
            compact=refund,
            reference=REF,
        )
        cases[refund] = media.render(spec, sources)
    return cases


@pytest.fixture(scope="module")
def complete(files, keys):
    return {code: pack.build(files[False], code, REF, 2, keys[0]) for code in ("SIM", "IMAGES")}


def _json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), "utf8")


def _images(root, raw, meta):
    with ZipFile(BytesIO(raw)) as z:
        for row in meta["deliver"]:
            file = root / row["name"]
            file.parent.mkdir(exist_ok=True, parents=True)
            file.write_bytes(z.read(row["name"]))


@pytest.mark.parametrize("platform", ["SIM", "IMAGES"])
@pytest.mark.parametrize("refund", [False, True])
def test_pack01_redacted_deliveries_and_independent_offline_verification(
    files, keys, platform, refund, tmp_path
):
    key, receiver = keys
    raw, meta = pack.build(files[refund], platform, REF, 3, key)
    assert pack.verify(raw, pin(key)) == meta
    assert pack.build(files[refund], platform, REF, 3, key) == (raw, meta)
    assert meta["sha256"] == sha(raw) and meta["bytes"] == len(raw) and meta["simulation"]
    assert not meta["production_open"] and not meta["field_signed"]
    assert not any(
        tag in raw for tag in (b"MOCK-PRIVATE-042", b"customer_id", b"object_ref", b"private_key")
    )
    assert len(meta["files"]) == ({"SIM": 5, "IMAGES": 3} if refund else {"SIM": 7, "IMAGES": 4})[platform]
    with ZipFile(BytesIO(raw)) as z:
        report = z.read("manifest.json")
        assert sha(report) == meta["manifest_sha256"]
        key.public_key().verify(z.read("manifest.sig"), report)
        body = json.loads(report)
        assert body["files"] == meta["files"] and meta["sha256"] not in report.decode()
        assert {r["name"] for r in body["files"]} == set(z.namelist()) - set(pack.RESERVED)
        assert refund == all(not name.startswith("02-return/") for name in z.namelist())
        for row in body["files"]:
            data = z.read(row["name"])
            assert row["bytes"] == len(data) and row["sha256"] == sha(data)
            assert data == next(
                files[refund][f] for f, (path, _, _) in pack.LAYOUT.items() if path == row["name"]
            )
    folder = (
        Path(os.environ.get("APPEAL_REPORT", tmp_path))
        / "pack"
        / platform
        / ("refund" if refund else "full")
    )
    folder.mkdir(exist_ok=True, parents=True)
    package = folder / "submission.zip"
    package.write_bytes(raw)
    packet = pack.receipt(meta, None, receiver)
    assert pack.verify_receipt(packet, meta, pin(receiver), None)
    assert packet["items"] == [dict(row, status="RECEIVED") for row in meta["deliver"]]
    _json(folder / "receipt.json", packet)
    _json(folder / "checks.json", dict(archive_pin=pin(key), receiver_pin=pin(receiver), meta=meta))
    args = [
        str(package),
        "--key",
        pin(key),
        "--receipt",
        str(folder / "receipt.json"),
        "--receiver-key",
        pin(receiver),
    ]
    if platform == "IMAGES":
        assert all(r["name"].endswith(".png") for r in meta["deliver"])
        assert meta["sha256"] not in {r["sha256"] for r in packet["items"]}
        _images(folder / "images", raw, meta)
        assert pack.verify_images(folder / "images", meta)
        args.extend(["--images", str(folder / "images")])
    else:
        assert meta["deliver"] == [dict(name="submission.zip", bytes=len(raw), sha256=sha(raw))]
    assert pack.main(args) == 0
    assert pack.main([str(package), "--key", pin(receiver)]) == 1
    assert (
        pack.main(
            [
                str(package),
                "--key",
                pin(key),
                "--receipt",
                str(folder / "receipt.json"),
                "--receiver-key",
                pin(key),
            ]
        )
        == 1
    )


@pytest.mark.parametrize("platform", ["TAOBAO", "PDD", "DOUDIAN"])
def test_pack02_live_platforms_closed(platform, files, keys):
    policy = pack.profiles()[platform]
    assert policy["mode"] == "BLOCKED" and not policy["allowed"] and "未核实" in policy["reason"]
    policy["allowed"] = True
    assert not pack.profiles()[platform]["allowed"]
    with pytest.raises(Problem, match="RULE_UNVERIFIED"):
        pack.build(files[False], platform, REF, 1, keys[0])


@pytest.mark.parametrize("platform", ["SIM", "IMAGES"])
def test_pack03_rule_expiry_blocks_delivery_but_permits_audit_and_retraction(
    platform, files, keys, complete, monkeypatch
):
    raw, meta = complete[platform]
    recipient = keys[1]
    first = pack.receipt(meta, None, recipient)
    monkeypatch.setattr(pack, "now", lambda: datetime(2030, 1, 1, tzinfo=UTC))
    assert not pack.profiles()[platform]["allowed"]
    assert pack.verify(raw, pin(keys[0])) == meta
    assert pack.verify_receipt(first, meta, pin(recipient))
    with pytest.raises(Problem, match="RULE_EXPIRED"):
        pack.build(files[False], platform, REF, 4, keys[0])
    with pytest.raises(Problem, match="RULE_EXPIRED"):
        pack.require_current(meta)
    with pytest.raises(Problem, match="RULE_EXPIRED"):
        pack.receipt(meta, None, recipient)
    cancel = pack.receipt(meta, first["id"], recipient)
    assert pack.verify_receipt(cancel, meta, pin(recipient), first["id"])
    with pytest.raises(Problem, match="RULE_EXPIRED"):
        pack.receipt(meta, cancel["id"], recipient)


@pytest.mark.parametrize("field", ["version", "max_total", "max_files", "max_bytes", "expires_at"])
def test_pack04_rule_change_rejects_previous_approval(field, keys, complete, monkeypatch):
    raw, meta = complete["SIM"]
    old = pack.PROFILES["SIM"][field]
    next_version = (
        "SIM-2"
        if field == "version"
        else ("2031-01-01T00:00:00.000Z" if field == "expires_at" else old - 1)
    )
    monkeypatch.setitem(pack.PROFILES["SIM"], field, next_version)
    with pytest.raises(Problem, match="RULE_CHANGED"):
        pack.require_current(meta)
    assert pack.verify(raw, pin(keys[0])) == meta


@pytest.mark.parametrize("platform", ["SIM", "IMAGES"])
@pytest.mark.parametrize("limit", ["max_files", "max_bytes", "max_total"])
def test_pack05_size_and_count_limits(platform, limit, keys, files, complete, monkeypatch):
    _, meta = complete[platform]
    actual = dict(
        max_files=len(meta["files"]),
        max_bytes=max(row["bytes"] for row in meta["files"]),
        max_total=sum(row["bytes"] for row in meta["deliver"]),
    )
    if limit == "max_total" and platform == "SIM":
        # The policy itself is signed. Shortening this decimal value reduces manifest size too.
        actual[limit] += len(str(actual[limit])) - len(str(pack.PROFILES[platform][limit]))
    monkeypatch.setitem(pack.PROFILES[platform], limit, actual[limit] - 1)
    with pytest.raises(Problem, match="ATTACHMENT_LIMIT"):
        pack.build(files[False], platform, REF, 2, keys[0])


@pytest.mark.parametrize("missing", list(pack.LAYOUT))
def test_pack06_incomplete_set(missing, files, keys):
    partial = dict(files[False])
    partial.pop(missing)
    with pytest.raises(Problem, match="INCOMPLETE_MATERIALS"):
        pack.build(partial, "SIM", REF, 2, keys[0])


@pytest.mark.parametrize(
    "platform,ref,rev",
    [
        ("WEB", REF, 2),
        ([], REF, 2),
        ("SIM", "手机号码", 2),
        ("IMAGES", REF, False),
        ("SIM", REF, 0),
        ("SIM", REF, 2**53),
    ],
)
def test_pack07_bounded_identifiers(platform, ref, rev, files, keys):
    with pytest.raises(Problem):
        pack.build(files[False], platform, ref, rev, keys[0])


@pytest.mark.parametrize("kind", ["metadata", "text", "video", "invalid", "size", "extra", "trailing"])
def test_pack08_actual_payload_validation(kind, files, sources, keys):
    broken = dict(files[False])
    if kind == "metadata":
        private = PngImagePlugin.PngInfo()
        private.add_text("comment", "PRIVATE")
        buffer = BytesIO()
        with Image.open(BytesIO(broken["seal.png"])) as im:
            im.save(buffer, "PNG", pnginfo=private)
        broken["seal.png"] = buffer.getvalue()
    elif kind == "text":
        broken["summary.pdf"] += b"BT (PRIVATE) Tj ET"
    elif kind == "video":
        broken["ship.mp4"] = sources["ship"]
    elif kind == "invalid":
        broken["return.mp4"] = b"0000ftypbroken"
    elif kind == "size":
        broken["ship.png"] = broken["summary.png"]
    elif kind == "trailing":
        for attachment in ("ship.mp4", "seal.png"):
            extra = dict(files[False])
            extra[attachment] += b"MOCK-PRIVATE-042"
            with pytest.raises(Problem, match="ATTACHMENT_INVALID"):
                pack.build(extra, "SIM", REF, 1, keys[0])
        return
    else:
        broken["../unsafe.png"] = broken["summary.png"]
    with pytest.raises(Problem, match="ATTACHMENT_INVALID"):
        pack.build(broken, "SIM", REF, 1, keys[0])


def unpack(raw):
    with ZipFile(BytesIO(raw)) as z:
        return {n: z.read(n) for n in z.namelist()}


@pytest.mark.parametrize(
    "change",
    [
        "payload",
        "missing",
        "extra",
        "signature",
        "manifest",
        "duplicate",
        "comment",
        "subdir",
        "compressed",
        "trailer",
        "prefix",
        "cut",
        "swap",
    ],
)
def test_pack09_file_tampering(change, complete, keys):
    raw, meta = complete["SIM"]
    entries = unpack(raw)
    name = "01-shipment/ship.png"
    if change == "payload":
        entries[name] = b"1" + entries[name][1:]
    if change == "swap":
        entries[name] = entries["02-return/return.png"]
    if change == "missing":
        entries.pop(name)
    if change == "extra":
        entries["04-proof/internal.txt"] = b"extra"
    if change == "signature":
        entries["manifest.sig"] = b"0" * 64
    if change == "manifest":
        entries["manifest.json"] += b" "
    if change == "subdir":
        entries["../ship.png"] = entries.pop(name)
    invalid = BytesIO()
    with ZipFile(invalid, "w", compression=ZIP_DEFLATED if change == "compressed" else 0) as z:
        for n, data in entries.items():
            z.writestr(n, data)
        if change == "comment":
            z.comment = b"private"
        if change == "duplicate":
            with pytest.warns(UserWarning, match="Duplicate"):
                z.writestr(name, b"duplicate")
    altered = invalid.getvalue()
    if change == "trailer":
        altered = raw + b"hidden"
    if change == "prefix":
        altered = b"hidden" + raw
    if change == "cut":
        altered = raw[:-7]
    with pytest.raises(Problem) as caught:
        pack.verify(altered, pin(keys[0]))
    if change in ("swap", "payload"):
        assert caught.value.code == "CHANGED_FILE" and caught.value.field == name
    assert pack.verify(raw, pin(keys[0])) == meta


@pytest.mark.parametrize(
    "name",
    [
        "receipt",
        "id",
        "received_at",
        "revision",
        "reference",
        "recipient",
        "status",
        "manifest_sha256",
        "items",
        "previous",
        "platform",
        "fingerprint",
        "signature",
    ],
)
def test_pack10_receipt_must_match_actual_approved_operation(name, complete, keys):
    _, meta = complete["IMAGES"]
    key = keys[1]
    ack = pack.receipt(meta, None, key)
    if name == "items":
        ack[name].pop()
    else:
        ack[name] = "SKIP"
    with pytest.raises(Problem):
        pack.verify_receipt(ack, meta, pin(key), None)


def test_pack11_independent_keys_prior_receipts_and_corrections(complete, keys, files, tmp_path):
    root = Path(os.environ.get("APPEAL_REPORT", tmp_path)) / "pack" / "correction"
    root.mkdir(exist_ok=True, parents=True)
    key, signer = keys
    raw, old = complete["SIM"]
    original = pack.receipt(old, None, signer)
    revoke = pack.receipt(old, original["id"], signer)
    updated, meta = pack.build(files[False], "SIM", REF, 3, key)
    revised = pack.receipt(meta, revoke["id"], signer)
    assert original["status"] == revised["status"] == "RECEIVED" and revoke["status"] == "RETRACTED"
    assert revised["id"] != original["id"] and updated != raw
    assert pack.verify_receipt(original, old, pin(signer))
    assert pack.verify_receipt(revoke, old, pin(signer), original["id"])
    assert pack.verify_receipt(revised, meta, pin(signer), revoke["id"])
    with pytest.raises(Problem):
        pack.verify_receipt(revised, old, pin(signer), revoke["id"])
    with pytest.raises(Problem):
        pack.verify_receipt(revoke, old, pin(signer), "SIM-" + "1" * 32)
    with pytest.raises(Problem):
        pack.verify_receipt(revised, meta, pin(key), revoke["id"])
    with pytest.raises(Problem):
        pack.verify_receipt(original, old, pin(signer), revoke["id"])
    with pytest.raises(Problem):
        pack.receipt(old, "#invalid", signer)
    (root / "initial.zip").write_bytes(raw)
    (root / "updated.zip").write_bytes(updated)
    for name, packet in (("initial", original), ("retract", revoke), ("update", revised)):
        _json(root / (name + ".json"), packet)
    _json(root / "pins.json", dict(archive_pin=pin(key), receiver_pin=pin(signer)))
    args = [
        str(root / "updated.zip"),
        "--key",
        pin(key),
        "--receiver-key",
        pin(signer),
        "--receipt",
        str(root / "update.json"),
    ]
    assert pack.main(args) == 1
    assert pack.main([*args, "--previous", revoke["id"]]) == 0


def test_pack12_valid_signature_wrong_scope_is_rejected(complete, keys):
    original, _ = complete["SIM"]
    payload = unpack(original)
    payload.pop("manifest.sig")
    doc = json.loads(payload.pop("manifest.json"))
    for patch in (dict(production_open=True), dict(secret="hidden"), dict(reference="abcd")):
        body = rfc8785.dumps({**doc, **patch})
        altered = pack._archive(payload, body, keys[0].sign(body))
        with pytest.raises(Problem):
            pack.verify(altered, pin(keys[0]))


@pytest.mark.parametrize("operation", ["replace", "remove", "extra", "reorder", "mismatch", "wrong_place"])
def test_pack13_itemized_images_and_filesystem(tmp_path, operation, complete, keys):
    raw, meta = complete["IMAGES"]
    _images(tmp_path, raw, meta)
    entry = tmp_path / meta["deliver"][0]["name"]
    if operation == "replace":
        data = entry.read_bytes()
        entry.write_bytes(b"0" + data[1:])
    elif operation == "remove":
        entry.unlink()
    elif operation == "extra":
        (tmp_path / "extra.txt").write_bytes(b"unlisted")
    elif operation == "wrong_place":
        entry.rename(tmp_path / "misplaced.png")
    else:
        altered = deepcopy(meta)
        if operation == "reorder":
            altered["deliver"].reverse()
        else:
            altered["deliver"][0]["sha256"] = "0" * 64
        with pytest.raises(Problem):
            pack.receipt(altered, None, keys[1])
        return
    with pytest.raises(Problem):
        pack.verify_images(tmp_path, meta)

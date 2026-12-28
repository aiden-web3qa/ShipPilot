"""Verify the signed station evidence and physical return references, without decoding media on WH1."""

import re
from hashlib import sha256

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from core.common import Problem, decode, digest, require
from edge.verify import verify as verify_receipt
from pilot import net_wire as wire
from pilot.verify_report import verify as verify_trial

STATIONS = ("ST-03", "RC-02")
META = {"station", "attempt", "parcel", "receipt", "net_g"}
CLIPS = {"top.ts", "side.ts"}
DOCS = {
    "manifest.json",
    "receipt.json",
    "objects.json",
    "receipt-key.json",
    "binding.json",
    "trial.json",
    "trace.json",
}
STILLS = {"lock.png", "terminal.png"}
RETURN_STILLS = {"open-reference.png", "side.png", "outside.png"}
INSPECTION = {
    "outside.png",
    "opened.png",
    "packaging.png",
    "ice.png",
    "product.png",
    "inspection.png",
    *CLIPS,
}
UUID = re.compile("[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
MIB = 1024 * 1024
MAX = {".ts": 256 * MIB, ".json": 4 * MIB, ".png": 16 * MIB}


def valid(ok):
    require(ok, 409, "ORIGINAL_PROOF")


def check_meta(meta):
    require(
        type(meta) is dict
        and set(meta) == META
        and meta["station"] in STATIONS
        and wire.hexkey(meta["attempt"], 32)
        and isinstance(meta["parcel"], str)
        and re.fullmatch("[A-Z0-9][A-Z0-9-]{5,39}", meta["parcel"])
        and isinstance(meta["receipt"], str)
        and UUID.fullmatch(meta["receipt"])
        and type(meta["net_g"]) is int
        and 0 <= meta["net_g"] <= 1_000_000,
        422,
        "ORIGINAL_META",
    )


def names(station):
    files = {"attempt.json", "chain.json", "scan.json"}
    files.update("clips/" + k for k in CLIPS)
    files.update("evidence/" + k for k in STILLS | DOCS)
    if station == "RC-02":
        files.update("evidence/" + k for k in RETURN_STILLS | {"intake.json"})
        files.update("intake/" + k for k in INSPECTION | {"result.json"})
    return files


def index(meta, files):
    check_meta(meta)
    expected = names(meta["station"])
    allowed = expected | ({"intake/other.png"} if meta["station"] == "RC-02" else set())
    require(isinstance(files, list) and len(expected) <= len(files) <= len(allowed), 422, "ORIGINAL_FILES")
    by_name = {}
    for f in files:
        require(
            isinstance(f, dict)
            and set(f) == {"name", "bytes", "sha256"}
            and isinstance(f["name"], str)
            and f["name"] in allowed
            and type(f["bytes"]) is int
            and 0 < f["bytes"] <= MAX["." + f["name"].rsplit(".", 1)[1]]
            and wire.hexkey(f["sha256"]),
            422,
            "ORIGINAL_FILES",
        )
        by_name[f["name"]] = f
    require(
        expected <= by_name.keys() and len(files) == len(by_name) and list(by_name) == sorted(by_name),
        422,
        "ORIGINAL_FILES",
    )
    return by_name


def _signed(raw):
    packet = decode(raw)
    valid(
        raw == rfc8785.dumps(packet)
        and set(packet) == {"report", "fingerprint", "sha256", "signature", "public_key"}
    )
    pub = bytes.fromhex(packet["public_key"])
    valid(sha256(pub).hexdigest() == packet["fingerprint"] and digest(packet["report"]) == packet["sha256"])
    Ed25519PublicKey.from_public_bytes(pub).verify(
        bytes.fromhex(packet["signature"]), bytes.fromhex(packet["sha256"])
    )
    return packet["report"]


def _intake(result, chain, report, files):
    from pilot import intake_media as media
    from pilot import intake_process as process
    from pilot import intake_scale as scale

    # Replay every scale window and video timing constraint against the signed weight.
    # Pixel decoding stays on the workstation; only byte digests are processed by WH1.
    expected = process._scope(report)
    events = result["events"]
    valid(set(events) == {"scan", "outside", "opened", *scale.LABELS, "inspection"})
    weights = scale.evaluate(
        result["measurements"], expected["protocol"], events, report["serial"]["locked_g"]
    )
    condition, note = process._judgement(result["condition"], result["note"])
    # A supervisor may change the judgement after reviewing the original stills.
    process._judgement(chain["condition"], chain["note"])
    valid(chain["net_g"] == weights["net_g"])
    present = {
        k[7:]: v["sha256"]
        for k, v in files.items()
        if k.startswith("intake/") and k != "intake/result.json"
    }
    valid(("other.png" in present) == (weights["other_g"] > 0))
    streams = result["streams"]
    valid([s["role"] for s in streams] == list(media.VIEWS))
    if not expected["simulated"]:
        valid(streams[0]["device_sha256"] != streams[1]["device_sha256"])
    for row in streams:
        media._timing(row, events, expected["simulated"])
        name = row["role"] + ".ts"
        valid(
            row["file"] == name
            and row["sha256"] == present[name]
            and row["bytes"] == files["intake/" + name]["bytes"]
        )
    expected.update(
        weights,
        started=result["started"],
        ended=result["ended"],
        condition=condition,
        note=note,
        measurements=result["measurements"],
        events=events,
        streams=streams,
        files=present,
    )
    valid(digest(expected) == digest(result))


def _receipt(proof, files, read, station):
    def doc(name):
        return decode(read("evidence/" + name + ".json"))

    key, m, packet, trial = doc("receipt-key"), doc("manifest"), doc("receipt"), doc("trial")
    pub = bytes.fromhex(key["public_key"])
    valid(
        sha256(pub).hexdigest() == proof["receipt_fingerprint"]
        and digest(m) == proof["manifest_sha256"]
        and packet["body"]["receipt_id"] == proof["receipt_id"]
    )
    verify_receipt(
        packet, m, "DEMO", doc("objects"), {key["key_id"]: Ed25519PublicKey.from_public_bytes(pub)}
    )
    valid(
        trial["report"]["format"] == "trial/1"
        and verify_trial(trial, proof["trial_fingerprint"]) == proof["report_sha256"]
    )
    batch = trial["report"]["batch"]
    valid(
        batch["station"] == m["station_id"] == station
        and batch["id"] == proof["batch_id"]
        and batch["status"] == "CLOSED"
        and batch["used"] == batch["limit"] == 1
        and batch["operator"] == m["operator_id"]
        and m["evidence_id"] == proof["evidence_id"]
        and m["session_id"] == proof["session_id"]
        and m["purpose"] == ("SHIPMENT" if station == "ST-03" else "RETURN")
    )
    # Verify actual stored byte counts as well as every object referenced by the signed receipt.
    signed = sorted((a["sha256"], a["bytes"]) for a in m["assets"])
    local = sorted(
        (v["sha256"], v["bytes"])
        for k, v in files.items()
        if k.startswith("clips/")
        or (k.startswith("evidence/") and (k.endswith(".png") or k == "evidence/trace.json"))
    )
    valid(signed == local and len(signed) == proof["assets"])
    return m


def details(read, station):
    chain = decode(read("chain.json"))
    weights = {}
    summary = {}
    if station == "RC-02":
        result = decode(read("intake/result.json"))
        weights = {k: result[k] for k in ("product_g", "ice_g", "packaging_g", "other_g")}
        summary = dict(
            gross_g=result["gross_g"],
            delta_g=result["delta_g"],
            preliminary=dict(condition=result["condition"], note=result["note"]),
        )
    return dict(chain=chain, weights=weights, summary=summary)


def _verify(meta, files, read):
    # The same closed set of report fields is bound into both existing station formats.
    from pilot.live_lane_source import SOURCE_FIELDS

    station = meta["station"]
    r = _signed(read("attempt.json"))
    lane = r["lane"]
    proof = lane["evidence"]
    valid(
        r["format"] == ("station-attempt/1" if station == "ST-03" else "return-attempt/1")
        and r["station"] == lane["station"] == station
        and r["attempt"] == meta["attempt"]
        and r["scanned"] is r["passed"] is lane["passed"] is True
        and not r["issues"]
        and not lane["issues"]
        and r["field_signed"] is r["production_open"] is False
        and proof["receipt_id"] == meta["receipt"]
        and proof["locked_g"] == r["serial"]["locked_g"]
        and proof["net_g"] == proof["locked_g"] - proof["tare_g"]
        and digest({k: r[k] for k in SOURCE_FIELDS}) == proof["source_sha256"]
    )
    valid(
        r["files"] == {k: files["clips/" + k]["sha256"] for k in CLIPS}
        and proof["files"] == {k[9:]: v["sha256"] for k, v in files.items() if k.startswith("evidence/")}
    )
    manifest = _receipt(proof, files, read, station)
    chain = decode(read("chain.json"))
    extra = {"actor", "approved_by", "mode", "condition", "note"}
    valid(
        set(chain) == META | extra
        and all(chain[k] == v for k, v in meta.items())
        and type(chain["net_g"]) is int
        and all(isinstance(chain[k], str) for k in extra)
        and chain["actor"].strip()
        and chain["approved_by"].strip()
        and len(chain["actor"]) <= 128
        and len(chain["approved_by"]) <= 128
        and chain["mode"] in ("SIMULATED", "HARDWARE")
    )
    scan = dict(at=r["scan_at"], attempt=r["attempt"])
    if chain["mode"] == "HARDWARE":
        valid(r["serial_simulated"] is r["camera_simulated"] is False)
    if station == "ST-03":
        valid(chain["condition"] == chain["note"] == "" and chain["net_g"] == proof["net_g"])
    else:
        result = decode(read("intake/result.json"))
        _intake(result, chain, r, files)
        valid(result["tracking"] == manifest["scan_value"])
        scan.update(station=station, tracking=result["tracking"])
        if chain["mode"] == "HARDWARE":
            valid(result["simulated"] is False)
    valid(decode(read("scan.json")) == scan)


def verify(meta, files, read):
    try:
        _verify(meta, files, read)
    except (
        ValueError,
        TypeError,
        IndexError,
        KeyError,
        InvalidSignature,
        AttributeError,
        ArithmeticError,
        RecursionError,
        Problem,
    ) as exc:
        raise Problem(409, "ORIGINAL_PROOF") from exc

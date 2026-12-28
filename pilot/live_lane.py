"""Seal, upload and retain the actual observed inputs in a disposable authenticated shipment."""

import hashlib
import json
from copy import deepcopy
from datetime import datetime
from pathlib import Path

import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from core.common import decode, digest
from core.evidence.register import coverage
from edge.media.timeline import clock, wall
from edge.runtime import transaction
from edge.seal import durable, fingerprint
from edge.verify import verify as verify_receipt
from pilot import field_lane
from pilot.field_record import lane_ok, read_file, require, store
from pilot.live_lane_source import Source, imported, points, timeline, validate
from pilot.verify_report import verify as verify_trial

EXTRA = {"FRAME": "lock.png", "SEAL": "terminal.png", "TRACE": "trace.json"}
DOCS = (
    "manifest.json",
    "receipt.json",
    "objects.json",
    "receipt-key.json",
    "trial.json",
    "binding.json",
    "trace.json",
)
NAMES = {*DOCS, "lock.png", "terminal.png"}
MAX_DOC = 4 * 1024 * 1024
MAX_STILL = 16 * 1024 * 1024


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _asset_hash(item):
    return item["bytes"], item["sha256"]


class Recorder(Source):
    def collect(self, evidence, trial):
        """Read the exact receipt, manifest and server object versions before stopping PostgreSQL."""
        folder = self.folder / "evidence"
        folder.mkdir(exist_ok=False)
        with transaction(self.env.edge) as db:
            row = db.execute(
                """select m.body, m.binding_json, t.packet, t.objects from sealed_manifest m
                join trusted_receipt t using(tenant,evidence_id) where m.tenant='DEMO' and m.evidence_id=?""",
                (evidence["evidence_id"],),
            ).fetchone()
        manifest, binding, packet, objects = (json.loads(r) for r in row)
        require(verify_receipt(packet, manifest, "DEMO", objects, self.env.keys))
        key_id = packet["body"]["key_id"]
        public = self.env.keys[key_id].public_bytes_raw()
        for asset, obj in zip(manifest["assets"], objects, strict=True):
            path = self.env.storage.path(obj["object_ref"], obj["version_id"])
            require(fingerprint(path) == _asset_hash(asset), "SERVER_BYTES")
            if asset["role"] == "VIDEO":
                require(asset["sha256"] == self.report["files"][asset["view"] + ".ts"], "SERVER_ORIGINAL")
            else:
                name = EXTRA[asset["role"]]
                raw = read_file(path, MAX_DOC if name == "trace.json" else MAX_STILL)
                require(_sha(raw) == asset["sha256"], "SERVER_EXPORT")
                with (folder / name).open("xb") as f:
                    f.write(raw)
                durable(folder / name)
        for name, data in [
            ("manifest.json", manifest),
            ("receipt.json", packet),
            ("objects.json", objects),
            ("receipt-key.json", dict(key_id=key_id, public_key=public.hex())),
            ("trial.json", trial),
            ("binding.json", binding),
        ]:
            store(folder / name, data)
        evidence.update(
            receipt_fingerprint=_sha(public),
            trial_fingerprint=trial["fingerprint"],
            source_sha256=self.source_hash,
            files={k: fingerprint(folder / k)[1] for k in sorted(NAMES)},
        )


def _documents(folder, index):
    require(
        folder.is_dir()
        and not folder.is_symlink()
        and not folder.is_junction()
        and set(index) == NAMES == {p.name for p in folder.iterdir()},
        "EVIDENCE_DIRECTORY",
    )
    docs = {}
    for name in NAMES:
        raw = read_file(folder / name, MAX_DOC if name in DOCS else MAX_STILL)
        require(_sha(raw) == index[name], "EVIDENCE_HASH")
        if name in DOCS:
            docs[name] = decode(raw)
            require(raw == rfc8785.dumps(docs[name]), "EVIDENCE_ENCODING")
        else:
            docs[name] = raw
    return docs


def _chain(docs, proof):
    packet = docs["receipt.json"]
    manifest = docs["manifest.json"]
    key = docs["receipt-key.json"]
    trial = docs["trial.json"]
    pub = bytes.fromhex(key["public_key"])
    require(
        _sha(pub) == proof["receipt_fingerprint"]
        and digest(manifest) == proof["manifest_sha256"]
        and packet["body"]["receipt_id"] == proof["receipt_id"]
        and verify_receipt(
            packet,
            manifest,
            "DEMO",
            docs["objects.json"],
            {key["key_id"]: Ed25519PublicKey.from_public_bytes(pub)},
        ),
        "RECEIPT_MISMATCH",
    )
    require(verify_trial(trial, proof["trial_fingerprint"]) == proof["report_sha256"], "TRIAL_SIGNATURE")
    b = trial["report"]["batch"]
    mapping = docs["binding.json"]
    require(
        b["id"] == proof["batch_id"]
        and b["status"] == "CLOSED"
        and b["used"] == b["limit"] == 1
        and b["remaining"] == 0
        and b["operator"] == manifest["operator_id"] == "fieldship"
        and b["station"] == manifest["station_id"] == "ST-03"
        and b["orders_sha256"] == digest([field_lane.ORDER])
        and mapping
        == dict(
            order_id=field_lane.ORDER,
            package_id="P-01",
            return_id=None,
            mapping_version=1,
            parent_evidence_id=None,
        )
        and manifest["evidence_id"] == proof["evidence_id"]
        and manifest["session_id"] == proof["session_id"]
        and manifest["purpose"] == "SHIPMENT"
        and manifest["scan_value"] == "OUT-0081"
        and manifest["local_ticket_id"] == "FIELD-ONE"
        and not coverage(manifest)
        and proof["assets"] == len(manifest["assets"]) == 5,
        "SHIPMENT_MISMATCH",
    )
    return manifest


def _weight(trace, m, report, origin):
    weight = m["weight"]
    parcel = report["serial"]["parcel"]
    measured = points(report["scan_at"], parcel, origin)
    lock = next(p for p in measured if p["stable"])
    require(
        trace["weight"] == weight
        and not trace["gaps"]
        and trace["raw_scale"] == []
        and weight["weighing_trace_json"] == measured
        and weight["gross_weight_g"] == parcel["locked_g"]
        and weight["weight_version"] == 2
        and weight["lock_seq"] == lock["seq"]
        and weight["weighed_at"] == wall(dict(recorded_at=m["recorded_at"], t0=origin), lock["mono_ms"])
        and all(weight[k] == v for k, v in field_lane.TARE.items())
        and weight["net_weight_g"] == parcel["locked_g"] - sum(field_lane.TARE.values()),
        "WEIGHT_MISMATCH",
    )
    return lock["mono_ms"]


def _media(folder, report, docs, m, trace, origin, lock):
    assets = m["assets"]
    require(
        [a["role"] for a in assets] == ["VIDEO", "VIDEO", "FRAME", "SEAL", "TRACE"]
        and assets[4]["sha256"] == digest(trace)
        and len(trace["stills"]) == 2,
        "ASSET_MISMATCH",
    )
    stills = {p["pts"]: None for p in trace["stills"]}
    combined = []
    pair = set()
    meta = dict(recorded_at=m["recorded_at"], t0=origin)
    for row, video in zip(report["camera"]["streams"], assets[:2], strict=True):
        start = origin + row["received_ms"]
        role = row["role"]
        require(
            video["source_asset_id"] is None
            and video["view"] == role
            and video["clock"] == clock(role, start, error=200)
            and video["captured_at"] == wall(meta, start)
            and _asset_hash(video) == _asset_hash(row),
            "ORIGINAL_BINDING",
        )
        frames, token = timeline(
            folder / "clips" / row["file"],
            row,
            video,
            report["camera_simulated"],
            lock,
            stills if role == "top" else None,
        )
        pair.add(token)
        combined.extend(frames)
    require(combined == trace["frames"] and len(pair) == 1, "FRAME_MISMATCH")
    top = [f for f in combined if f["view"] == "top"]
    for i, target in enumerate((lock, top[-1]["ms"])):
        point = next(f for f in reversed(top) if f["ms"] <= target)
        ref = trace["stills"][i]
        snap = assets[i + 2]
        image = docs[EXTRA[snap["role"]]]
        require(
            ref
            == dict(
                asset=snap["asset_id"],
                event_ms=target,
                actual_ms=point["ms"],
                source=point["id"],
                pts=point["pts"],
            )
            and 0 <= target - point["ms"] <= 200
            and snap["captured_at"] == wall(meta, point["ms"])
            and snap["source_asset_id"] == point["id"]
            and snap["view"] == "top"
            and _asset_hash(snap) == (len(image), _sha(image))
            and image == stills[point["pts"]],
            "STILL_BINDING",
        )


def verify(folder: Path, report: dict, lane: dict):
    """Recheck against the caller's independently authenticated attempt, without the disposable DB."""
    try:
        source_hash = validate(folder, report)
        proof = lane["evidence"]
        require(
            lane["field_signed"] is lane["production_open"] is False
            and lane_ok(lane, report["serial"]["locked_g"])
            and proof["source_sha256"] == source_hash,
            "ATTEMPT_SCOPE",
        )
        docs = _documents(folder / "evidence", proof["files"])
        m = _chain(docs, proof)
        trace = docs["trace.json"]
        require(trace["imported"] == imported(report, source_hash, proof["batch_id"]), "TRACE_SCOPE")
        events = trace["events"]
        require(
            events[0]["kind"] == "START"
            and events[-1]["kind"] == "ORIGINALS_CHECKED"
            and events[-1]["body"]["source_sha256"] == source_hash
            and any(e["kind"] == "FIXED_TEST_TARE" and e["body"] == field_lane.TARE for e in events)
            and sum(e["kind"] == "SEAL" for e in events) == 1
            and datetime.fromisoformat(report["scan_at"]) <= datetime.fromisoformat(m["recorded_at"]),
            "TRACE_TIMELINE",
        )
        origin = events[0]["tick_ms"]
        lock = _weight(trace, m, report, origin)
        _media(folder, report, docs, m, trace, origin, lock)
    except Exception as exc:
        raise ValueError("INVALID_ORIGINAL_EVIDENCE") from exc
    return True


def bind(folder: Path, report: dict) -> dict:
    """Never retry against a different device or synthesize substitutes on failure."""
    try:
        snapshot = deepcopy(report)
        require(not snapshot.get("issues") and snapshot.get("lane") is None, "NOT_NEW")
        source_hash = validate(folder, snapshot)
        dest = folder / "evidence"
        require(not dest.exists() and not dest.is_symlink() and not dest.is_junction(), "EXISTS")
    except Exception:
        return dict(
            passed=False,
            issues=["ORIGINAL_INPUT"],
            station=field_lane.STATION,
            simulated=True,
            field_signed=False,
            production_open=False,
            steps=[],
            evidence={},
        )
    source = Recorder(folder, snapshot, source_hash)
    lane = field_lane.run_lane(
        snapshot["serial"]["tracking"], snapshot["serial"]["locked_g"], _source=source
    )
    if source.error:
        lane["passed"] = False
        lane["issues"].append(source.error)
    if lane["passed"]:
        try:
            verify(folder, report, lane)
        except ValueError:
            lane["passed"] = False
            lane["issues"].append("ORIGINAL_VERIFY")
    return lane

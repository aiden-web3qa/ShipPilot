"""Offline return verification. The station journal must authenticate the outer attempt first."""

import json
from datetime import datetime
from uuid import UUID

import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from core.common import decode, digest
from core.evidence.register import coverage
from edge.runtime import transaction
from edge.seal import durable, fingerprint
from edge.verify import verify as verify_receipt
from pilot import field_lane, rc_business, rc_capture
from pilot.field_record import read_file, require, store
from pilot.live_lane import MAX_DOC, MAX_STILL, _sha, _weight
from pilot.rc_business_media import (
    CUSTODY,
    MAPPING,
    RECEIVER,
    STATION,
    STILLS,
    TICKET,
    TRACKING,
    context,
    verify_frames,
)
from pilot.verify_report import verify as verify_trial

DOCS = (
    "manifest.json",
    "receipt.json",
    "objects.json",
    "receipt-key.json",
    "trial.json",
    "binding.json",
    "intake.json",
    "trace.json",
)
NAMES = {*DOCS, *STILLS}


def collect(source, proof, trial, intake):
    folder = source.folder / "evidence"
    folder.mkdir(exist_ok=False)
    with transaction(source.env.edge) as db:
        row = db.execute(
            """select m.body,m.binding_json,t.packet,t.objects from sealed_manifest m
               join trusted_receipt t using(tenant,evidence_id) where m.tenant='DEMO' and m.evidence_id=?""",
            (proof["evidence_id"],),
        ).fetchone()
    manifest, binding, receipt, objects = (json.loads(v) for v in row)
    require(verify_receipt(receipt, manifest, "DEMO", objects, source.env.keys))
    key_id = receipt["body"]["key_id"]
    public = source.env.keys[key_id].public_bytes_raw()
    for asset, obj, name in zip(
        manifest["assets"], objects, (None, None, *STILLS, "trace.json"), strict=True
    ):
        path = source.env.storage.path(obj["object_ref"], obj["version_id"])
        require(fingerprint(path) == (asset["bytes"], asset["sha256"]), "SERVER_BYTES")
        if name is None:
            require(
                asset["role"] == "VIDEO"
                and asset["sha256"] == source.report["files"][asset["view"] + ".ts"],
                "SERVER_ORIGINAL",
            )
        else:
            raw = read_file(path, MAX_DOC if name == "trace.json" else MAX_STILL)
            require(_sha(raw) == asset["sha256"], "SERVER_EXPORT")
            with (folder / name).open("xb") as f:
                f.write(raw)
            durable(folder / name)
    for name, data in zip(
        DOCS[:-1],
        (manifest, receipt, objects, dict(key_id=key_id, public_key=public.hex()), trial, binding, intake),
        strict=True,
    ):
        store(folder / name, data)
    proof.update(
        receipt_fingerprint=_sha(public),
        trial_fingerprint=trial["fingerprint"],
        source_sha256=source.source_hash,
        files={name: fingerprint(folder / name)[1] for name in sorted(NAMES)},
    )


def _documents(folder, index):
    require(
        folder.is_dir()
        and not folder.is_symlink()
        and not folder.is_junction()
        and set(index) == NAMES == {p.name for p in folder.iterdir()},
        "RETURN_DIRECTORY",
    )
    docs = {}
    for name in NAMES:
        path = folder / name
        raw = read_file(path, MAX_DOC if name in DOCS else MAX_STILL)
        require(path.stat().st_nlink == 1 and _sha(raw) == index[name], "RETURN_HASH")
        if name in DOCS:
            docs[name] = decode(raw)
            require(raw == rfc8785.dumps(docs[name]), "RETURN_ENCODING")
        else:
            docs[name] = raw
    return docs


def _intake(data, m, proof):
    request, ack = data["receipt"], data["ack"]
    inspection, result, case = data["inspection"], data["result"], data["case"]
    (lot,) = case["lots"]
    (history,) = lot["history"]
    require(
        request["local_ticket_id"] == ack["local_ticket_id"] == lot["ticket"] == TICKET
        and request["storage_slot"] == CUSTODY["slot"]
        and request["hand_off_id"] == CUSTODY["hand_off_id"]
        and request["mapping_version"] == lot["mapping"] == 1
        and request["received_at"] == ack["received_at"]
        and datetime.fromisoformat(request["received_at"]) >= datetime.fromisoformat(m["recorded_at"])
        and request["evidence_id"] == inspection["evidence_id"] == lot["id"] == proof["evidence_id"]
        and ack["return_id"]
        == case["return_id"]
        == proof["return_id"]
        == result["return_id"]
        == MAPPING["return_id"]
        and case["order_id"] == MAPPING["order_id"]
        and case["status"] == proof["case_status"] == "IN_REVIEW"
        and ack["intake_id"] == inspection["intake_id"] == proof["intake_id"] == lot["intake"]
        and result["inspect_id"] == proof["inspect_id"]
        and result["status"] == proof["inspection_status"] == "MANUAL"
        and not result["alert_flags"]
        and not lot["missing"]
        and lot["bound"]
        and lot["custody"] == CUSTODY
        and lot["integrity"] == "VERIFIED"
        and lot["gross"] == proof["locked_g"]
        and lot["net"] == proof["net_g"]
        and inspection["observed_tracking"] == TRACKING
        and inspection["observed_seal"] is None
        and lot["assets"] == inspection["asset_ids"] == [a["asset_id"] for a in m["assets"]]
        and inspection["weight_version"] == lot["weight"] == 2
        and inspection["input_version"] == result["input_version"] == 1
        and inspection["scope"] == history["scope"] == "FULL"
        and inspection["condition_notes"] == history["notes"] == [rc_business.NOTE]
        and ack["case_version"] == inspection["case_version"] == request["case_version"] + 1
        and result["case_version"] == case["version"] == ack["case_version"] + 1,
        "RC_INTAKE_SCOPE",
    )
    for key in ("inspect_id", "intake_id"):
        require(str(UUID(proof[key])) == proof[key], "RC_IDENTIFIERS")


def _events(trace, m, report, proof):
    require(trace["imported"] == context(report, proof["source_sha256"], proof["batch_id"]), "RC_CONTEXT")
    events = trace["events"]
    kinds = [e["kind"] for e in events]
    expected = [
        "START",
        "FIRST_FRAME",
        "OUTSIDE",
        "FIXED_TEST_TARE",
        "SET_TARE",
        "RETURN_OPEN",
        "UNPACK_COMPONENTS",
        "SEAL",
        "ORIGINALS_CHECKED",
    ]
    require(
        [k for k in kinds if k in expected] == expected
        and kinds[0] == "START"
        and kinds[-1] == "ORIGINALS_CHECKED"
        and kinds.count("WEIGHT") == 2
        and kinds.count("LOOKUP") == 1,
        "RC_EVENT_ORDER",
    )
    facts = {e["kind"]: e["body"] for e in events}
    require(
        facts["OUTSIDE"]["local_ticket_id"] == TICKET
        and facts["OUTSIDE"]["station_id"] == STATION
        and all(facts["OUTSIDE"][k] == v for k, v in CUSTODY.items())
        and facts["ORIGINALS_CHECKED"]["source_sha256"] == proof["source_sha256"]
        and facts["START"]["operator"] == RECEIVER
        and facts["START"]["ticket"] == TICKET
        and facts["FIXED_TEST_TARE"] == field_lane.TARE
        and facts["RETURN_OPEN"] == dict(locked_mg=proof["locked_g"] * 1000, actor=RECEIVER)
        and facts["UNPACK_COMPONENTS"]["matched"] is True
        and facts["UNPACK_COMPONENTS"]["source"] == "SIMULATED"
        and facts["UNPACK_COMPONENTS"]["goods_g"] == proof["net_g"]
        and facts["SEAL"]["shift_ticket_id"] == m["shift_ticket_id"],
        "RC_EVENT_BINDING",
    )
    return events[0]["tick_ms"]


def verify_return(folder, report, lane):
    source_hash = rc_capture.validate(folder, report)
    proof = lane["evidence"]
    require(
        lane["station"] == STATION
        and (report.get("lane") is None or report["lane"] == lane)
        and report.get("platform_connected", False) is False
        and report.get("inspection_simulated", True) is True
        and lane["passed"] is lane["simulated"] is True
        and not lane["issues"]
        and lane["field_signed"] is lane["production_open"] is False
        and tuple(lane["steps"]) == rc_business.STEPS
        and proof["opening_simulated"]
        is proof["inspection_simulated"]
        is proof["components_simulated"]
        is True
        and proof["locked_g"] == report["serial"]["locked_g"]
        and proof["tare_g"] == sum(field_lane.TARE.values())
        and proof["net_g"] == proof["locked_g"] - proof["tare_g"]
        and proof["used"] == proof["receipts"] == 1
        and proof["remaining"] == proof["pending"] == 0
        and proof["next_blocked"] == "TRIAL_LIMIT"
        and source_hash == proof["source_sha256"],
        "RC_SCOPE",
    )
    docs = _documents(folder / "evidence", proof["files"])
    packet, key, m, trial = [docs[k + ".json"] for k in ("receipt", "receipt-key", "manifest", "trial")]
    pub = bytes.fromhex(key["public_key"])
    require(
        _sha(pub) == proof["receipt_fingerprint"]
        and digest(m) == proof["manifest_sha256"]
        and packet["body"]["receipt_id"] == proof["receipt_id"]
        and verify_receipt(
            packet,
            m,
            "DEMO",
            docs["objects.json"],
            {key["key_id"]: Ed25519PublicKey.from_public_bytes(pub)},
        ),
        "RC_SIGNATURE",
    )
    require(verify_trial(trial, proof["trial_fingerprint"]) == proof["report_sha256"], "RC_TRIAL_SIGNATURE")
    batch = trial["report"]["batch"]
    require(
        batch["id"] == proof["batch_id"]
        and batch["status"] == "CLOSED"
        and batch["used"] == batch["limit"] == 1
        and batch["remaining"] == 0
        and batch["operator"] == m["operator_id"] == RECEIVER
        and batch["station"] == m["station_id"] == STATION
        and batch["orders_sha256"] == digest([field_lane.ORDER])
        and docs["binding.json"] == MAPPING
        and m["evidence_id"] == proof["evidence_id"]
        and m["session_id"] == proof["session_id"]
        and m["shift_ticket_id"] == proof["shift_ticket_id"]
        and m["purpose"] == "RETURN"
        and m["scan_value"] == TRACKING
        and m["local_ticket_id"] == TICKET
        and not coverage(m)
        and proof["assets"] == len(m["assets"]) == 8
        and datetime.fromisoformat(report["scan_at"]) <= datetime.fromisoformat(m["recorded_at"]),
        "RC_BINDING",
    )
    _intake(docs["intake.json"], m, proof)
    trace = docs["trace.json"]
    origin = _events(trace, m, report, proof)
    lock = _weight(trace, m, report, origin)
    verify_frames(folder, report, docs, m, trace, origin, lock)

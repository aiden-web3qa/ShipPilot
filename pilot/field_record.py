"""Offline integrity checks for one bounded ST-03 attempt, including failed runs."""

import hashlib
import math
import os
import re
from pathlib import Path

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from core.common import Problem, decode, digest
from pilot.devices import LIMIT_G
from pilot.field_lane import STEPS
from pilot.field_serial import trace_ok
from pilot.ports import LIGHTS, PACKAGES, REFERENCES, VIEWS
from pilot.verify_report import sign

FORMAT = "field-station/1"
MAX_REPORT = 512 * 1024
HEX = re.compile("[a-f0-9]{64}")


def require(condition, reason="INVALID_RECORD"):
    if not condition:
        raise ValueError(reason)


def store(path, data):
    raw = rfc8785.dumps(data)
    with path.open("xb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    return hashlib.sha256(raw).hexdigest()


def read_file(path, maximum):
    require(path.is_file() and not path.is_symlink() and not path.is_junction(), "UNSAFE_FILE")
    with path.open("rb") as f:
        raw = f.read(maximum + 1)
    require(0 < len(raw) <= maximum, "INVALID_SIZE")
    return raw


def serial_ok(data, simulated):
    if not data or data["passed"] is not True or data["issues"]:
        return False
    rows = data["calibration"] + [data["parcel"]]
    refs = [(g, pos) for g in REFERENCES for pos in ("中心", "偏载")] + [(2280, "包裹")]
    return (
        data["simulated"] is simulated
        and data["tracking"] == "OUT-0081"
        and data["failed_step"] is None
        and [(r["reference_g"], r["position"]) for r in rows] == refs
        and data["locked_g"] == rows[-1]["locked_g"]
        and all(
            r["passed"] is True
            and r["zero_before"] is True
            and r["zero_after"] is True
            and type(r["locked_g"]) is int
            and abs(r["error_g"]) <= LIMIT_G
            and r["error_g"] == r["locked_g"] - r["reference_g"]
            and 0 < r["lock_ms"] <= 5000
            and trace_ok(r, data["protocol"])
            for r in rows
        )
    )


def camera_ok(data, simulated):
    if not data or data["passed"] is not True or data["issues"]:
        return False
    rows = data["streams"]
    return (
        data["simulated"] is simulated
        and data["station"] == "ST-03"
        and data["timing_origin"] == "scan"
        and data["timing_passed"] is True
        and not data["timing_issues"]
        and [x["role"] for x in rows] == list(VIEWS)
        and len({x["sha256"] for x in rows}) == 2
        and abs(rows[0]["received_ms"] - rows[1]["received_ms"]) <= 200
        and all(
            x["passed"] is True
            and x["verified"] is True
            and not x["issues"]
            and x["file"] == x["role"] + ".ts"
            and HEX.fullmatch(x["sha256"])
            and 0 < x["bytes"] <= 256 * 1024**2
            and x["frames"] == x["fps"] * x["seconds"] > 0
            and 0 <= x["received_ms"] <= x["first_ms"] <= 1000
            and x["first_ms"] <= x["flush_ms"]
            and x["max_gap_ms"] * x["fps"] <= 1700
            and x["received_ms"] < x["last_received_ms"] <= x["flush_ms"]
            and x["max_read_ms"] <= 400
            and x["actual_fps_x100"] >= 90 * x["fps"]
            and not x["timing_issues"]
            for x in rows
        )
    )


def gate(report):
    checks = []
    serial, camera = report["serial"], report["camera"]
    if not serial_ok(serial, report["serial_simulated"]):
        checks.append("SERIAL_CHECK")
    if not camera_ok(camera, report["camera_simulated"]):
        checks.append("CAMERA_CHECK" if camera else "NOT_RECORDED")
    if not checks and not report["serial_simulated"] and not report["camera_simulated"]:
        lock = serial["parcel"].get("scan_to_lock_ms")
        if type(lock) is not int or not all(
            x["received_ms"] <= lock <= x["last_received_ms"] for x in camera["streams"]
        ):
            checks.append("WEIGHT_OUTSIDE_VIDEO")
    return checks


def lane_ok(lane, gross):
    if not lane or lane["passed"] is not True or lane["issues"]:
        return False
    e = lane["evidence"]
    return (
        lane["simulated"] is True
        and lane["station"] == "ST-03"
        and tuple(lane["steps"]) == STEPS
        and e["locked_g"] == gross
        and e["tare_g"] == 480
        and e["net_g"] == gross - 480
        and e["next_blocked"] == "TRIAL_LIMIT"
        and e["used"] == e["receipts"] == 1
        and e["remaining"] == e["pending"] == 0
        and e["assets"] >= 4
        and all(HEX.fullmatch(e[k]) for k in ("manifest_sha256", "report_sha256"))
        and all(e[k] for k in ("batch_id", "session_id", "evidence_id", "receipt_id"))
    )


def file_index(folder):
    files = {}
    root = folder / "clips"
    require(not root.is_symlink() and not root.is_junction(), "UNSAFE_CLIP")
    if root.exists():
        for path in sorted(root.iterdir()):
            require(
                path.name in ("top.ts", "side.ts")
                and path.is_file()
                and not path.is_symlink()
                and not path.is_junction()
                and path.stat().st_size <= 256 * 1024**2,
                "UNSAFE_CLIP",
            )
            with path.open("rb") as media:
                files[path.name] = hashlib.file_digest(media, "sha256").hexdigest()
    return files


def check(report):
    require(report["format"] == FORMAT and report["station"] == "ST-03")
    require(report["package"] in PACKAGES and report["light"] in LIGHTS)
    require(re.fullmatch("[a-f0-9]{32}", report["attempt"]))
    for key in ("serial_simulated", "camera_simulated", "passed", "scanned"):
        require(type(report[key]) is bool)
    require(HEX.fullmatch(report["profile_sha256"]))
    if report["passed"]:
        require(report["fault"] == report["visual"] == "NORMAL")
        require(report["started"] <= report["ended"], "CLOCK_REVERSED")
        require(report["camera"]["scenario"] == report["visual"])
    require(
        report["simulated"] is True
        and report["production_open"] is False
        and report["field_signed"] is False
    )
    for name in ("serial", "camera", "lane"):
        obj = report[name]
        if obj is not None:
            sim = report.get(name + "_simulated", True)
            require(
                obj["simulated"] is sim and obj["field_signed"] is False and obj["production_open"] is False
            )
    require(isinstance(report["issues"], list) and all(type(i) is str and i for i in report["issues"]))
    require(report["passed"] == (not report["issues"]))
    if report["lane"] is not None or report["passed"]:
        require(report["scanned"] and not gate(report), "DEVICE_GATE")
        require(
            report["files"] == {s["file"]: s["sha256"] for s in report["camera"]["streams"]},
            "CLIP_MISMATCH",
        )
        if report["passed"]:
            require(lane_ok(report["lane"], report["serial"]["locked_g"]), "LANE_GATE")


def seal(folder, report):
    report["files"] = file_index(folder)
    check(report)
    envelope = sign(Ed25519PrivateKey.generate(), report)
    return store(folder / "report.json", envelope)


def verify(folder: Path, sha256: str):
    """Pin to the hash separately saved by the operator, not a key read from the same file."""
    require(HEX.fullmatch(sha256), "EXPECTED_SHA256")
    require(not folder.is_symlink() and not folder.is_junction(), "UNSAFE_PATH")
    raw = read_file(folder / "report.json", MAX_REPORT)
    require(hashlib.sha256(raw).hexdigest() == sha256, "REPORT_MISMATCH")
    try:
        packet = decode(raw)
        report = packet["report"]
        require(raw == rfc8785.dumps(packet) and packet["sha256"] == digest(report))
        public = bytes.fromhex(packet["public_key"])
        require(hashlib.sha256(public).hexdigest() == packet["fingerprint"])
        Ed25519PublicKey.from_public_bytes(public).verify(
            bytes.fromhex(packet["signature"]), bytes.fromhex(packet["sha256"])
        )
        require(file_index(folder) == report["files"], "CLIP_MISMATCH")
        check(report)
        return report
    except (
        Problem,
        KeyError,
        AttributeError,
        TypeError,
        InvalidSignature,
        IndexError,
        OverflowError,
    ) as exc:
        raise ValueError("INVALID_RECORD") from exc


def statistics(reports):
    """Group only identical hardware settings. Keep failures in the scan denominator."""
    groups: dict = {}
    seen = set()
    for item in reports:
        key = item["profile_sha256"]
        require(item["attempt"] not in seen, "DUPLICATE_ATTEMPT")
        seen.add(item["attempt"])
        groups.setdefault(key, []).append(item)
    result = []
    for key, batch in groups.items():
        scans = [r for r in batch if r["scanned"]]
        delays = sorted(
            s["first_ms"]
            for r in scans
            for s in (r["camera"] or {}).get("streams", [])
            if s["role"] == "top" and s.get("verified") is True and type(s.get("first_ms")) is int
        )
        result.append(
            dict(
                profile_sha256=key,
                serial_simulated=batch[0]["serial_simulated"],
                camera_simulated=batch[0]["camera_simulated"],
                attempts=len(batch),
                scans=len(scans),
                failed=sum(not r["passed"] for r in batch),
                missing=len(scans) - len(delays),
                over_1s=sum(t > 1000 for t in delays),
                p50_ms=delays[math.ceil(0.50 * len(delays)) - 1] if delays else None,
                p95_ms=delays[math.ceil(0.95 * len(delays)) - 1] if delays else None,
                max_ms=max(delays, default=None),
                scenes=len({(r["package"], r["light"]) for r in batch if r["passed"]}),
            )
        )
    return result

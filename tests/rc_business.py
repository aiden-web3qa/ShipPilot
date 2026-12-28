"""RC-02 acceptance against the actual one-item loopback gateway and offline originals."""

import json
import shutil
from copy import deepcopy
from uuid import uuid4

import pytest
import rfc8785

from core.common import digest, now, utc
from pilot import rc_business as business
from pilot import rc_business_proof as proof
from pilot import rc_capture


@pytest.fixture(scope="module")
def verified(tmp_path_factory):
    folder = tmp_path_factory.mktemp("rc-originals")
    report = dict(
        station="RC-02",
        format="return-attempt/1",
        attempt=uuid4().hex,
        started=utc(now()),
        profile_sha256=rc_capture.profile(),
        package="普通箱",
        light="早间",
        fault="NORMAL",
        visual="NORMAL",
        serial_simulated=True,
        camera_simulated=True,
        simulated=True,
        production_open=False,
        field_signed=False,
        scanned=False,
        lane=None,
        issues=[],
    )
    rc_capture.sample(report, folder)
    assert not report["issues"]
    lane = business.bind(folder, report)
    assert lane["passed"], (lane["steps"], lane["issues"])
    report["lane"] = lane
    return folder, report


def test_return_one_box_authenticated(verified):
    folder, report = verified
    lane = report["lane"]
    assert business.verify(folder, report, lane)
    assert tuple(lane["steps"]) == business.STEPS
    assert not lane["production_open"] and not lane["field_signed"] and lane["simulated"]
    evidence = lane["evidence"]
    assert (evidence["locked_g"], evidence["tare_g"], evidence["net_g"]) == (2280, 480, 1800)
    assert (evidence["return_id"], evidence["case_status"], evidence["inspection_status"]) == (
        "R-01",
        "IN_REVIEW",
        "MANUAL",
    )
    assert (
        evidence["receipts"] == 1 and evidence["pending"] == 0 and evidence["next_blocked"] == "TRIAL_LIMIT"
    )
    assert (
        evidence["inspection_simulated"]
        and evidence["components_simulated"]
        and evidence["opening_simulated"]
    )


def test_return_receipt_points_to_originals(verified):
    folder, report = verified

    def load(name):
        return json.loads((folder / "evidence" / name).read_bytes())

    item = load("manifest.json")
    assert item["station_id"] == "RC-02" and item["scan_value"] == "IN-9016" and item["purpose"] == "RETURN"
    assert item["operator_id"] == "fieldreturn"
    receipt = load("receipt.json")["body"]
    assert digest(item) == receipt["manifest_sha256"] == report["lane"]["evidence"]["manifest_sha256"]
    assert item["evidence_id"] == receipt["evidence_id"]
    assert len(receipt["objects"]) == 8
    for i, view in enumerate(["top", "side"]):
        assert (
            item["assets"][i]["sha256"] == receipt["objects"][i]["sha256"] == report["files"][view + ".ts"]
        )
    assert [a["role"] for a in item["assets"]] == [
        "VIDEO",
        "VIDEO",
        "FRAME",
        "FRAME",
        "SEAL",
        "FRAME",
        "RETURN_OPEN",
        "TRACE",
    ]
    assert load("trace.json")["imported"]["opening_basis"] == "SIMULATED_FIRST_FRAME_AFTER_LOCK"
    assert load("binding.json") == business.MAPPING


@pytest.mark.parametrize(
    "file", [*sorted(proof.NAMES), "unexpected.json", "top.ts", "side.ts", "scan.json"]
)
def test_return_reject_altered_files(verified, tmp_path, file):
    folder, report = verified
    target = tmp_path / "attempt"
    shutil.copytree(folder, target)
    parent = (
        target
        if file == "scan.json"
        else (target / "clips" if file.endswith(".ts") else target / "evidence")
    )
    with (parent / file).open("ab") as stream:
        stream.write(b"changed")
    with pytest.raises(ValueError, match="INVALID_RETURN_EVIDENCE"):
        business.verify(target, report, report["lane"])


@pytest.mark.parametrize(
    "field,value",
    [
        ("station", "ST-03"),
        ("passed", False),
        ("production_open", True),
        ("field_signed", True),
        ("simulated", False),
        ("steps", []),
        ("issues", ["RC_FAILURE"]),
        ("receipt_id", "bad"),
        ("evidence_id", "bad"),
        ("intake_id", "bad"),
        ("inspect_id", "bad"),
        ("return_id", "R-02"),
        ("source_sha256", "0" * 64),
        ("manifest_sha256", "0" * 64),
        ("receipt_fingerprint", "0" * 64),
        ("trial_fingerprint", "0" * 64),
        ("batch_id", "bad"),
        ("net_g", 0),
        ("receipts", 2),
        ("inspection_simulated", False),
        ("opening_simulated", False),
        ("components_simulated", False),
        ("inspection_status", "APPROVED"),
        ("case_status", "CLOSED"),
        ("remaining", 1),
        ("pending", 1),
    ],
)
def test_return_reject_wrong_binding(verified, field, value):
    folder, report = verified
    lane = deepcopy(report["lane"])
    dest = lane if field in lane else lane["evidence"]
    assert field in dest
    dest[field] = value
    with pytest.raises(ValueError, match="INVALID_RETURN_EVIDENCE"):
        business.verify(folder, dict(report, lane=lane), lane)


@pytest.mark.parametrize(
    "name,field,value",
    [
        ("binding", "return_id", "R-02"),
        ("binding", "order_id", "O-2602"),
        ("receipt", "signature_b64", "AAAA"),
        ("manifest", "station_id", "ST-03"),
        ("trace", "gaps", ["CAMERA"]),
        ("intake", "result", {"inspect_id": "fake"}),
        ("intake", "ack", {"intake_id": "fake"}),
    ],
)
def test_return_reject_reindexed_attachments(verified, tmp_path, name, field, value):
    folder, report = verified
    target = tmp_path / "attempt"
    shutil.copytree(folder, target)
    name += ".json"
    path = target / "evidence" / name
    doc = json.loads(path.read_bytes())
    doc[field] = value
    path.write_bytes(rfc8785.dumps(doc))
    lane = deepcopy(report["lane"])
    lane["evidence"]["files"][name] = digest(doc)
    with pytest.raises(ValueError, match="INVALID_RETURN_EVIDENCE"):
        business.verify(target, dict(report, lane=lane), lane)


@pytest.mark.parametrize(
    "mode", ["new", "scope", "station", "tracking", "camera", "issue", "attempt", "reuse", "folder"]
)
def test_return_reject_before_database(verified, tmp_path, monkeypatch, mode):
    folder, base = verified
    report = deepcopy(base)
    report["lane"] = None
    if mode == "new":
        report["lane"] = base["lane"]
    if mode == "scope":
        report["production_open"] = True
    if mode == "station":
        report["station"] = "ST-03"
    if mode == "tracking":
        report["serial"]["tracking"] = "OUT-0081"
    if mode == "camera":
        report["camera"]["station"] = "ST-03"
    if mode == "issue":
        report["issues"] = ["CAMERA_CHECK"]
    if mode == "attempt":
        report["attempt"] = uuid4().hex
    if mode == "folder":
        folder = tmp_path
    monkeypatch.setattr(business, "_run", lambda *a: pytest.fail("unexpected database startup"))
    result = business.bind(folder, report)
    assert result["passed"] is False and not result["steps"] and "FAILED_ORIGINAL_INPUT" in result["issues"]


def test_return_runtime_errors_are_private(verified, tmp_path, monkeypatch):
    folder, base = verified
    report = deepcopy(base)
    report["lane"] = None
    shutil.copytree(folder / "clips", tmp_path / "clips")
    shutil.copyfile(folder / "scan.json", tmp_path / "scan.json")

    def fail(source, steps, evidence):
        steps.extend(business.STEPS[:3])
        raise RuntimeError("secret database path")

    monkeypatch.setattr(business, "_run", fail)
    result = business.bind(tmp_path, report)
    assert result["issues"] == ["RC_RUNTIME", "FAILED_DUAL_APPROVAL"] and "secret" not in str(result)


@pytest.mark.parametrize(
    "field,value", [("platform_connected", True), ("inspection_simulated", False), ("lane", {})]
)
def test_return_reject_false_attestations(verified, field, value):
    folder, report = verified
    with pytest.raises(ValueError, match="INVALID_RETURN_EVIDENCE"):
        business.verify(folder, dict(report, **{field: value}), report["lane"])


@pytest.mark.parametrize(
    "exc,expected",
    [
        (ValueError("SCANNER_SERIAL_NUMBER"), "RC_RUNTIME"),
        (business.sqlite3.OperationalError("secret"), "RC_DATABASE_IO"),
        (business.httpx.ReadTimeout("local url"), "RC_GATEWAY_TIMEOUT"),
        (OSError("local path"), "RC_STORAGE_IO"),
        (ValueError("CLIP_DIGEST"), "CLIP_DIGEST"),
    ],
)
def test_return_safe_codes(exc, expected):
    assert business._reason(exc) == expected

"""Original-media import via a disposable authenticated ST-03 gateway and a simulated bench."""

import hashlib
import json
import shutil
from copy import deepcopy
from uuid import uuid4

import pytest
import rfc8785

from core.common import digest, now, utc
from pilot import field_lane, field_record, field_station
from pilot import live_lane as lane
from pilot.live_lane_source import timeline, validate


def _load(path):
    return json.loads(path.read_bytes())


@pytest.fixture(scope="module")
def originals(tmp_path_factory):
    folder = tmp_path_factory.mktemp("station-live-lane")
    report = dict(
        station="ST-03",
        format="station-attempt/1",
        attempt=uuid4().hex,
        started=utc(now()),
        profile_sha256=field_station._profile(None, None, "NORMAL", "NORMAL"),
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
    field_station.sample(report, folder, None, None, None, original=True)
    assert not report["issues"], report["issues"]
    report["files"] = field_record.file_index(folder)
    return folder, report


@pytest.fixture(scope="module")
def sealed(originals):
    folder, report = originals
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(field_lane, "replay", lambda *a, **kw: pytest.fail("unexpected weight synthesis"))
        result = lane.bind(folder, report)
    assert result["passed"] and not result["issues"], result
    return folder, report, result


def test_live_lane_proof_survives_original_database_cleanup(sealed):
    folder, report, result = sealed
    proof = result["evidence"]
    assert result["simulated"] and not result["field_signed"] and not result["production_open"]
    assert result["steps"] == list(field_lane.STEPS)
    assert proof["used"] == proof["receipts"] == 1 and proof["remaining"] == proof["pending"] == 0
    assert proof["next_blocked"] == "TRIAL_LIMIT"
    assert proof["net_g"] == 1800 and proof["assets"] == 5
    assert lane.verify(folder, report, result)
    root = folder / "evidence"
    assert set(proof["files"]) == lane.NAMES
    manifest = _load(root / "manifest.json")
    rec = _load(root / "receipt.json")["body"]
    assert digest(manifest) == proof["manifest_sha256"] == rec["manifest_sha256"]
    for i, view in enumerate(("top", "side")):
        asset, obj = manifest["assets"][i], rec["objects"][i]
        assert asset["view"] == view and asset["role"] == "VIDEO" and asset["source_asset_id"] is None
        original = (folder / "clips" / (view + ".ts")).read_bytes()
        assert hashlib.sha256(original).hexdigest() == asset["sha256"] == obj["sha256"]
        assert len(original) == asset["bytes"] == obj["bytes"]
    assert [a["role"] for a in manifest["assets"][2:]] == ["FRAME", "SEAL", "TRACE"]
    assert {a["source_asset_id"] for a in manifest["assets"][2:4]} == {manifest["assets"][0]["asset_id"]}
    trace = _load(root / "trace.json")
    parcel = report["serial"]["parcel"]
    assert trace["imported"]["parcel"] == parcel and trace["imported"]["scan_at"] == report["scan_at"]
    assert trace["imported"]["tare_basis"] == "FIXED_TEST_PARCEL"
    points = manifest["weight"]["weighing_trace_json"]
    rows = [r for r in parcel["trace"] if r["phase"] == "LOAD"]
    assert [r["mg"] for r in rows] == [p["weight_g"] * 1000 for p in points]
    assert [r["mono_ms"] for r in rows] == [p["mono_ms"] - points[0]["mono_ms"] for p in points]
    assert [p["seq"] for p in points if p["stable"]] == [manifest["weight"]["lock_seq"]]
    assert len(points) > manifest["weight"]["lock_seq"]
    assert (
        not trace["raw_scale"]
        and trace["stills"][0]["event_ms"] == trace["events"][0]["tick_ms"] + parcel["scan_to_lock_ms"]
    )
    assert trace["stills"][1]["actual_ms"] == max(f["ms"] for f in trace["frames"] if f["view"] == "top")


def test_live_lane_does_not_overwrite_finished_evidence(sealed):
    folder, report, result = sealed
    assert lane.bind(folder, report)["issues"] == ["ORIGINAL_INPUT"]
    assert lane.verify(folder, report, result)


@pytest.mark.parametrize("name", sorted(lane.NAMES))
def test_live_lane_rejects_changed_artifact_even_with_refreshed_local_file_index(sealed, tmp_path, name):
    folder, report, original = sealed
    result = deepcopy(original)
    work = tmp_path / "copy"
    shutil.copytree(folder, work)
    path = work / "evidence" / name
    if name.endswith(".json"):
        data = _load(path)
        if name == "receipt.json":
            data["signature_b64"] = "AAAA"
        elif name == "trial.json":
            data["report"]["batch"]["remaining"] = 1
        elif name == "manifest.json":
            data["station_id"] = "RC-02"
        elif name == "objects.json":
            data[0]["version_id"] = "other"
        elif name == "trace.json":
            data["imported"]["parcel"]["locked_g"] += 1
        elif name == "receipt-key.json":
            data["public_key"] = "00" * 32
        else:
            data["order_id"] = "other"
        path.write_bytes(rfc8785.dumps(data))
    else:
        path.write_bytes(path.read_bytes() + b"!")
    result["evidence"]["files"][name] = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="INVALID_ORIGINAL_EVIDENCE"):
        lane.verify(work, report, result)


@pytest.mark.parametrize("case", ["swap", "scan", "truncated", "foreign", "missing", "extra"])
def test_live_lane_refuses_missing_or_crossed_files_before_db(originals, tmp_path, case, monkeypatch):
    folder, report = originals
    work = tmp_path / "candidate"
    work.mkdir()
    shutil.copytree(folder / "clips", work / "clips")
    shutil.copyfile(folder / "scan.json", work / "scan.json")
    top, side = work / "clips/top.ts", work / "clips/side.ts"
    if case == "swap":
        a, b = top.read_bytes(), side.read_bytes()
        top.write_bytes(b)
        side.write_bytes(a)
    elif case == "scan":
        (work / "scan.json").write_text("{}")
    elif case == "truncated":
        side.write_bytes(side.read_bytes()[:-188])
    elif case == "foreign":
        top.write_bytes(side.read_bytes())
    elif case == "missing":
        side.rename(work / "outside.ts")
    else:
        (work / "clips/other").touch()
    monkeypatch.setattr(field_lane, "run_lane", lambda *a, **kw: pytest.fail("must stop before database"))
    assert lane.bind(work, report)["issues"] == ["ORIGINAL_INPUT"]
    assert not (work / "evidence").exists()


@pytest.mark.parametrize(
    "case", ["barcode", "weight", "lock", "flag", "production", "epoch", "resolution", "gate"]
)
def test_live_lane_rejects_input_mismatches(originals, case):
    folder, original = originals
    report = deepcopy(original)
    parcel = report["serial"]["parcel"]
    if case == "barcode":
        report["serial"]["tracking"] = "OTHER"
    elif case == "weight":
        parcel["trace"][3]["mg"] = 1
    elif case == "lock":
        parcel["lock_ms"] += 50
    elif case == "flag":
        report["serial_simulated"] = False
    elif case == "production":
        report["production_open"] = True
    elif case == "epoch":
        parcel["scan_to_lock_ms"] = 45000
    elif case == "resolution":
        report["camera"]["streams"][0]["width"] = 9000
    else:
        report["camera"]["timing_passed"] = False
    with pytest.raises(ValueError):
        validate(folder, report)


def test_live_lane_resists_relabelled_simulated_camera(originals):
    folder, report = originals
    row = report["camera"]["streams"][0]
    asset = dict(asset_id="TOP", clock=lane.clock("top", row["received_ms"]))
    with pytest.raises(ValueError, match="CLIP_MARKER"):
        timeline(folder / "clips/side.ts", row, asset, True, report["serial"]["parcel"]["scan_to_lock_ms"])

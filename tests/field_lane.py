"""One isolated H08 run and fast fail-closed checks, without physical I/O."""

import json
import re
from copy import deepcopy
from pathlib import Path
from uuid import UUID

import pytest

from pilot import field_lane as lane


def test_fl01_end_to_end_auth_seal_replay_limit_and_proof(tmp_path, monkeypatch):
    for key in ("LOCALAPPDATA", "SHIP_BACKUP_DIR", "SHIP_WITNESS_DIR"):
        monkeypatch.setenv(key, str(tmp_path))
    folders = []
    tempdir = lane.TemporaryDirectory

    def observe(**kw):
        manager = tempdir(**kw)
        folders.append(Path(manager.name))
        return manager

    monkeypatch.setattr(lane, "TemporaryDirectory", observe)
    result = lane.run_lane("OUT-0081", 2281)
    assert result["passed"] and not result["issues"], result
    assert result["simulated"] and not result["production_open"] and not result["field_signed"]
    assert result["station"] == "ST-03" and result["steps"] == list(lane.STEPS)
    assert len(folders) == 1 and not folders[0].exists()
    assert not list(tmp_path.iterdir())
    e = result["evidence"]
    assert e["locked_g"] == 2281 and e["tare_g"] == 480 and e["net_g"] == 1801
    assert e["assets"] >= 4 and e["next_blocked"] == "TRIAL_LIMIT"
    assert e["used"] == e["receipts"] == 1 and e["remaining"] == e["pending"] == 0
    assert len({UUID(e[k]) for k in ("session_id", "batch_id", "receipt_id", "evidence_id")}) == 4
    assert all(re.fullmatch("[a-f0-9]{64}", e[k]) for k in ("manifest_sha256", "report_sha256"))
    assert not any(
        word in json.dumps(result)
        for word in ("Bearer ", "token", "password", "OUT-0081", "fieldlead", "fieldpeer")
    )


@pytest.mark.parametrize(
    ("label", "weight", "code"),
    [
        ("OUT-0081\r\n", 2280, "LANE_LABEL"),
        ("IN-9016", 2280, "LANE_LABEL"),
        ("PRIVATE-LABEL", 2280, "LANE_LABEL"),
        ("OUT-0081", 2277, "LANE_GROSS"),
        ("OUT-0081", 2283, "LANE_GROSS"),
        ("OUT-0081", 2280.0, "LANE_GROSS"),
        ("OUT-0081", "2280", "LANE_GROSS"),
        ("OUT-0081", True, "LANE_GROSS"),
    ],
)
def test_fl02_input_fails_before_opening_temp(label, weight, code, monkeypatch):
    monkeypatch.setattr(lane, "TemporaryDirectory", lambda **kw: pytest.fail("unexpected workspace"))
    result = lane.run_lane(label, weight)
    assert not result["passed"] and result["issues"] == [code]
    assert result["evidence"] == {} and result["steps"] == [] and label not in json.dumps(result)


def test_fl03_startup_error_does_not_expose_custom_locations(monkeypatch):
    def broken(**kw):
        raise OSError("PRIVATE-PATH")

    monkeypatch.setattr(lane, "TemporaryDirectory", broken)
    result = lane.run_lane("OUT-0081", 2282)
    assert not result["passed"] and result["issues"] == ["LANE_RUNTIME", "FAILED_ISOLATED_WORKSPACE"]
    assert "PRIVATE-PATH" not in json.dumps(result)


@pytest.mark.parametrize(
    ("kind", "code"),
    [
        ("missing", "LANE_RECEIPT"),
        ("wrong_target", "LANE_RECEIPT"),
        ("wrong_digest", "LANE_RECEIPT"),
        ("partial", "LANE_RECEIPT"),
        ("unbound", "LANE_RECEIPT"),
        ("replacement", "LANE_RECEIPT_CHANGED"),
    ],
)
def test_fl04_signed_receipt_must_match_sealed_complete_parcel(monkeypatch, kind, code):
    sealed = dict(id="one", digest="digest")
    first: dict = dict(
        verified=True,
        receipt=dict(evidence_id="one", manifest_sha256="digest", receipt_id="original"),
        remote=dict(integrity="VERIFIED", binding="BOUND", completeness="COMPLETE", missing_items=[]),
    )
    second = deepcopy(first)
    if kind == "missing":
        first["receipt"] = None
    elif kind == "wrong_target":
        first["receipt"]["evidence_id"] = "other"
    elif kind == "wrong_digest":
        first["receipt"]["manifest_sha256"] = "other"
    elif kind == "partial":
        first["remote"]["completeness"] = "PARTIAL"
    elif kind == "unbound":
        first["remote"]["binding"] = "UNBOUND"
    else:
        second["receipt"]["receipt_id"] = "changed"
    items = iter([first, second])
    monkeypatch.setattr(lane, "_archive", lambda h: next(items))
    monkeypatch.setattr(lane, "_post", lambda *args: dict(state="VERIFIED"))
    with pytest.raises(lane._Stopped, match=code):
        lane._receipt(None, sealed)

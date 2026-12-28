"""RC-02 operator checks, exact fault criteria and persistent shift records."""

import json
import sys
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

import pytest

from pilot import rc_demo, rc_review, rc_station
from pilot.live_service import next_parcel
from pilot.rc_log import SUMMARY, verify_run
from pilot.rc_service import ReturnService


def run_cmd(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["RC02", *map(str, args)])
    return rc_station.main()


def test_previous_shift_is_separate(tmp_path, monkeypatch):
    with ReturnService(tmp_path) as first:
        blocked = next_parcel(first, visual="FRAME_GAP")
    original = rc_review.snapshot(tmp_path, first.pin, True)
    original_bytes = original.read_bytes()
    with ReturnService(tmp_path) as second:
        second.acknowledge(blocked["attempt"], "ISOLATED")
        next_parcel(second, fault="WRONG_BARCODE")
    with pytest.raises(ValueError, match="REPORT_MISMATCH"):
        verify_run(tmp_path, first.pin)
    assert verify_run(tmp_path, first.pin, historical=True)["hold"] == blocked["attempt"]
    assert verify_run(tmp_path, second.pin)["attempts"] == 2
    assert run_cmd(monkeypatch, "history", "--home", tmp_path, "--pin", first.pin) == 1
    assert original.read_bytes() == original_bytes
    assert run_cmd(monkeypatch, "rebuild", "--home", tmp_path, "--pin", second.pin) == 0
    assert run_cmd(monkeypatch, "verify", "--home", tmp_path, "--pin", second.pin) == 0
    with ReturnService(tmp_path) as third:
        third.wait()
    assert rc_review.snapshot(tmp_path, first.pin, historical=True) == original
    assert verify_run(tmp_path, second.pin, historical=True)["reviewed"] == 1
    old = tmp_path / "history" / (first.pin + ".json")
    old.write_bytes(b"{}")
    with pytest.raises(ValueError, match="REPORT_MISMATCH"):
        verify_run(tmp_path, first.pin, historical=True)


def test_rebuild_will_not_replace_tampered_files(tmp_path, monkeypatch):
    with ReturnService(tmp_path) as s:
        next_parcel(s, fault="WRONG_BARCODE")
    options = ["--home", tmp_path, "--pin", s.pin]
    source = (tmp_path / SUMMARY).read_bytes()
    assert run_cmd(monkeypatch, "verify", *options) == 2
    assert run_cmd(monkeypatch, "rebuild", *options) == 0
    html = rc_review.snapshot(tmp_path, s.pin)
    html.write_bytes(b"keep")
    assert run_cmd(monkeypatch, "rebuild", *options) == 2
    assert html.read_bytes() == b"keep" and (tmp_path / SUMMARY).read_bytes() == source


def test_empty_shift(tmp_path, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _: "stop")
    assert run_cmd(monkeypatch, "serve", "--home", tmp_path) == 0
    assert "尚未发起" in next(tmp_path.glob("review-*/index.html")).read_text("utf8")


@pytest.mark.parametrize(
    "key",
    [
        "SCALE_DISCONNECT",
        "WRONG_DEVICE",
        "CAMERA_CHECK",
        "BIND_FAILED",
        "INTERRUPTED",
        "SCALE_DRIFT",
        "MULTIPLE_SCANS",
        "WEIGHT_OUTSIDE_VIDEO",
        "DEVICE_CHANGED",
        "DISK_LOW",
        "OPERATOR_CANCELLED",
    ],
)
def test_diagnosis(key):
    assert rc_review.help_for([key]) == rc_review.ADVICE[key]
    assert rc_review.help_for(["SERIAL_CHECK", key]) == rc_review.ADVICE[key]


@pytest.mark.parametrize("value", ["??", "short", "0" * 63, "../", "I" * 64])
def test_invalid_pin(tmp_path, monkeypatch, value):
    assert run_cmd(monkeypatch, "history", "--home", tmp_path, "--pin", value) == 2
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("mode", ["demo", "serve", "inspect"])
def test_options_wont_mix(tmp_path, monkeypatch, mode):
    assert run_cmd(monkeypatch, mode, "--home", tmp_path, "--pin", "1" * 64) == 2
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("mode", ["unknown", "few", "failed", "zero"])
def test_read_only_inventory(tmp_path, mode, monkeypatch):
    def read():
        if mode == "failed":
            raise OSError("private name")
        return ["serial-private"] * {"unknown": 2, "few": 1, "zero": 0}[mode]

    monkeypatch.setattr(rc_station.field_serial, "list_devices", read)
    monkeypatch.setattr(rc_station.field_camera, "list_devices", read)
    assert rc_station.inventory(tmp_path) == 3
    result = json.loads(next(tmp_path.glob("*.json")).read_bytes())
    assert not result["matched"] and not result["production_open"] and not result["acquired"]
    assert "private" not in str(result)
    assert ("MISSING_CAMERAS" in result["issues"]) == (mode in ("few", "zero"))
    assert (result["serial"] is None) == (mode == "failed")


@pytest.mark.parametrize("name", ["serial", "cameras"])
def test_absent_hardware_config(tmp_path, name):
    (tmp_path / (name + ".json")).write_text("{}")
    with pytest.raises(ValueError):
        rc_station.configs(tmp_path)


def test_no_implicit_hardware(tmp_path, monkeypatch):
    answers = iter(["5", ""])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert run_cmd(monkeypatch) == 2
    assert not list(tmp_path.iterdir())


def test_cannot_redirect_device_names(tmp_path, monkeypatch):
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert run_cmd(monkeypatch, "inspect", "--show-ids", "--home", tmp_path) == 2


@pytest.mark.parametrize("value", ["./a.", "a ", "sub./b", "r./a."])
def test_malformed_output(value):
    with pytest.raises(ValueError):
        rc_station.local(Path(value))


@pytest.fixture(scope="module")
def reports(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("faults")
    data = {}
    with ReturnService(tmp) as s:
        for _, params, reason in rc_demo.PLAN:
            if not reason:
                continue
            row = next_parcel(s, **params)
            key = row["attempt"]
            rep = json.loads((tmp / "attempts" / key / "attempt.json").read_bytes())["report"]
            rc_demo.check_item(rep, params, reason)
            data[params.get("fault", params.get("visual"))] = (rep, params, reason)
            if s.status()["hold"]:
                s.acknowledge(key, "ISOLATED")
    return data


@pytest.mark.parametrize(
    "name,mutation",
    [
        ("SCALE_DISCONNECT", "stage"),
        ("WRONG_BARCODE", "stage"),
        ("PARCEL_DISCONNECT", "stage"),
        ("PARCEL_DISCONNECT", "video"),
        ("PARCEL_DISCONNECT", "side"),
        ("FRAME_GAP", "frames"),
        ("FRAME_GAP", "time"),
        ("FRAME_GAP", "unknown"),
        ("FRAME_GAP", "side"),
        ("FRAME_GAP", "io"),
    ],
)
def test_exact_reasons(reports, name, mutation):
    rep, p, reason = deepcopy(reports[name])
    if mutation == "stage":
        rep["serial"]["failed_step"] = "BIND"
    if mutation == "video":
        rep["camera"]["passed"] = False
    if mutation == "side":
        del rep["files"]["side.ts"]
    if mutation == "frames":
        rep["camera"]["streams"][0]["frames"] = 18
    if mutation == "time":
        rep["camera"]["streams"][0]["max_gap_ms"] = 250
    if mutation == "unknown":
        rep["issues"].append("CAMERA_IO")
    if mutation == "io":
        rep["camera"]["streams"][0]["issues"] = ["DISK_LOW"]
    with pytest.raises(ValueError):
        rc_demo.check_item(rep, p, reason)


def test_real_report_has_no_download(tmp_path, monkeypatch):
    key = uuid4().hex
    rep = dict(
        camera_simulated=False,
        scanned=True,
        package="普通箱",
        light="早间",
        camera={
            "streams": [{"file": name, "frames": 20, "first_ms": 80} for name in ["top.ts", "side.ts"]]
        },
        lane={"evidence": {"net_g": 1800, "intake_id": "test", "locked_g": 2280, "tare_g": 480}},
    )
    monkeypatch.setattr(rc_review, "unpack", lambda *a: rep)
    result = rc_review._panel(
        tmp_path,
        dict(pin="pin", review=False, row={"attempt": key, "state": "VERIFIED", "receipt": "test"}),
        1,
        None,
        {},
    )
    assert "download" not in result and "<video" not in result and "clips/top.ts" in result

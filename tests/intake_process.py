"""RC-02 supplement tests. All camera frames, scanner bytes and weights are generated locally."""

import json
import os
import shutil
import time
from copy import deepcopy

import pytest
import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from pilot import field_record, rc_capture, rc_log
from pilot import field_serial as wire
from pilot import intake_media as media
from pilot import intake_process as process
from pilot import intake_scale as scale
from pilot.verify_report import sign
from tests.field_camera import config as camera_profile
from tests.field_serial import profile as serial_profile
from tests.rc_business import verified as verified


@pytest.fixture(scope="module")
def signed(verified):
    base, source = verified
    report = dict(source, passed=True)
    field_record.store(base / "attempt.json", sign(Ed25519PrivateKey.generate(), report))
    return base, report


@pytest.fixture(scope="module")
def completed(tmp_path_factory, signed):
    base, r = signed
    pin = rc_log.contents(base)
    out = tmp_path_factory.mktemp("intake") / "run"
    steps = []
    result = process.run(
        base,
        r,
        out=out,
        prompt=lambda text: steps.append(text) is None,
        inspect=lambda: ("DAMAGED", "封口漏液"),
    )
    assert rc_log.contents(base) == pin
    assert process.verify(base, r, result, out=out)
    return out, result, steps


def test_signed_replay_including_actual_media_and_trace(signed, completed):
    base, r = signed
    out, result, steps = completed
    assert result == json.loads((out / "result.json").read_bytes())
    assert {p.name for p in out.iterdir()} == {
        "top.ts",
        "side.ts",
        "result.json",
        *(k + ".png" for k in media.FRAMES),
    }
    assert len(steps) == 15 and "复扫" in steps[1] and "再开箱" in steps[2] and "连续拆包" in steps[3]
    assert "破损" in steps[-1] and "封口漏液" in steps[-1]
    assert result["condition"] == "DAMAGED" and result["note"] == "封口漏液"
    assert result["simulated"] and result["opening_simulated"] and result["components_simulated"]
    assert not result["production_open"] and not result["platform_connected"] and not result["field_signed"]
    assert result["evidence_id"] == r["lane"]["evidence"]["evidence_id"]
    assert result["receipt_id"] == r["lane"]["evidence"]["receipt_id"]
    assert result["gross_g"] == 2280 and result["net_g"] == result["product_g"] == 1800
    assert (
        result["packaging_g"] == 180
        and result["ice_g"] == 300
        and result["other_g"] == 0
        and result["delta_g"] == 0
    )
    assert result["measurements"][2]["state"] == "ABSENT"
    assert all(s["frames"] >= 80 for s in result["streams"])
    with pytest.raises(ValueError, match="INTAKE_EXISTS"):
        process.run(base, r, out=out)
    with pytest.raises(ValueError, match="INTAKE_OVERLAP"):
        process.run(base, r, out=base / "more")
    changed = deepcopy(r)
    changed["lane"]["evidence"]["receipt_id"] = "another"
    with pytest.raises(ValueError, match="INTAKE_SOURCE"):
        process.verify(base, changed, result, out=out)


def test_without_ice_with_additional_items(tmp_path, signed):
    base, r = signed
    out = tmp_path / "other"
    result = process.run(base, r, out=out, other_present=True, ice_present=False)
    assert result["measurements"][1]["state"] == "ABSENT" and result["ice_g"] == 0
    assert result["other_g"] == 60 and result["net_g"] == 2040
    assert "other.png" in result["files"]
    assert process.verify(base, r, result, out=out)


@pytest.mark.parametrize(
    "field",
    [
        "delta",
        "trace",
        "order",
        "timer",
        "absence",
        "simulated",
        "scope",
        "files",
        "foreign",
        "decision",
        "frame",
        "wrong_camera",
        "content",
        "hardlink",
        "duplicate",
    ],
)
def test_changed_output_is_not_accepted(tmp_path, signed, completed, field):
    _, r = signed
    old, value, _ = completed
    out = shutil.copytree(old, tmp_path / "review")
    result = deepcopy(value)
    rows = result["measurements"]
    if field == "delta":
        result["net_g"] -= 30
    elif field == "trace":
        rows[0]["trace"][4]["stable"] = False
    elif field == "order":
        rows.reverse()
    elif field == "timer":
        rows[0]["trace"][0]["at_ms"] = 0
    elif field == "absence":
        rows[2]["g"] = 10
    elif field == "simulated":
        result["components_simulated"] = False
    elif field == "scope":
        result["receipt_id"] = "foreign"
    elif field == "files":
        result["files"]["extra.png"] = "0" * 64
    elif field == "foreign":
        (out / "extra").write_bytes(b"")
    elif field == "decision":
        result["note"] = " "
    elif field == "frame":
        shutil.copyfile(out / "outside.png", out / "opened.png")
    elif field == "wrong_camera":
        shutil.copyfile(out / "side.ts", out / "top.ts")
        result["streams"][0].update(
            sha256=result["streams"][1]["sha256"], bytes=result["streams"][1]["bytes"]
        )
    elif field == "content":
        with (out / "top.ts").open("ab") as f:
            f.write(b"X")
    elif field == "hardlink":
        os.link(out / "side.ts", tmp_path / "link")
    elif field == "duplicate":
        result["streams"].append(result["streams"][0])
    (out / "result.json").write_bytes(rfc8785.dumps(result))
    with pytest.raises(ValueError):
        process.verify_artifacts(r, result, out=out)


@pytest.mark.parametrize("fault", scale.FAULTS)
def test_serial_faults(fault):
    origin = time.monotonic_ns()

    def accept(_):
        driver.tick += 100 * wire.MS

    def clock():
        return (driver.tick - origin) // wire.MS

    driver = scale.Virtual(fault, accept, origin, 2280, True, False)
    with pytest.raises(ValueError, match=fault):
        rows, events = scale.collect(driver, wire.ASCII, origin, accept, clock, True, False)
        events["inspection"] = clock() + 500
        scale.evaluate(rows, wire.ASCII, events, 2280)


@pytest.mark.parametrize("fault", media.FAULTS)
def test_video_faults(tmp_path, fault):
    streams = media.simulate(tmp_path, "ab" * 16, 850, fault)
    events = dict.fromkeys(media.FRAMES, 700) | dict(scan=100, inspection=850)
    with pytest.raises(ValueError):
        media.check(tmp_path, streams, events, True, "ab" * 16, False, write=True)
    assert not (tmp_path / "result.json").exists()


@pytest.mark.parametrize(
    ("condition", "note"),
    [
        ("INTACT", "*" + ("a" * 200)),
        ("DAMAGED", "  "),
        ("SHORT", ""),
        ("WRONG", "a\nb"),
        ("UNCERTAIN", ""),
        ("AUTO_REFUND", "ok"),
        ("INTACT", False),
    ],
)
def test_disallow_missing_or_invalid_notes(condition, note):
    with pytest.raises(ValueError):
        process._judgement(condition, note)


@pytest.mark.parametrize("step", [0, 1, 2, 3, 4, 7, 11, 14])
def test_cancelled_capture_cannot_publish(tmp_path, signed, step):
    base, r = signed
    seen = []

    def cancel(text):
        seen.append(text)
        return len(seen) <= step

    out = tmp_path / "stopped"
    with pytest.raises(ValueError, match="OPERATOR_CANCELLED"):
        process.run(base, r, out=out, prompt=cancel)
    assert out.is_dir() and not (out / "result.json").exists()
    assert len(seen) == step + 1


def test_real_configuration_cannot_fall_back_to_simulation(tmp_path):
    serial, cameras = serial_profile(), camera_profile()
    report = dict(profile_sha256=rc_capture.profile(serial, cameras), serial_simulated=False)
    for options, code in [
        ({}, "PROFILE_MISMATCH"),
        (dict(serial=serial), "INCOMPLETE_CONFIG"),
        (dict(serial=serial, cameras=cameras), "OPERATOR_REQUIRED"),
        (dict(serial=serial, cameras=cameras, fault="WRONG_BARCODE"), "INTAKE_FAULT"),
    ]:
        with pytest.raises(ValueError, match=code):
            process.run(tmp_path, report, out=tmp_path / "real", **options)
    assert not (tmp_path / "real").exists()

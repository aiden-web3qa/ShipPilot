"""End-to-end and fault-injected acceptance of the local ST-03 controller."""

import hashlib
import json
import shutil
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

from pilot import field_camera, field_record, field_station, live, live_lane, live_service
from pilot.live_log import Journal, verify_run
from pilot.live_service import Service, next_parcel


def load(path):
    return json.loads(path.read_bytes())


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    root = tmp_path_factory.mktemp("running") / "ST-03"
    with Service(root) as service:
        current = service.wait()
        ok = next_parcel(service)
        assert ok["state"] == "VERIFIED", ok
        assert service.submit(ok["attempt"], boot=current["boot"], epoch=current["epoch"]) == ok
    return root, service.pin, ok


def test_live_files_survive_destruction_of_isolated_databases(sample):
    home, pin, row = sample
    report = verify_run(home, pin)
    assert report["attempts"] == report["verified"] == 1 and not report["hold"]
    assert report["state"] == "STOPPED" and row["net_g"] == 1800
    folder = home / "attempts" / row["attempt"]
    manifest = load(folder / "evidence/manifest.json")
    assert hashlib.sha256((folder / "evidence/manifest.json").read_bytes()).hexdigest() == row["manifest"]
    assert len(manifest["assets"]) == 5
    for view in ("top", "side"):
        clip = folder / "clips" / (view + ".ts")
        original = [a for a in manifest["assets"] if a["role"] == "VIDEO" and a["view"] == view]
        assert len(original) == 1
        assert original[0]["sha256"] == row[view] == hashlib.sha256(clip.read_bytes()).hexdigest()
        assert original[0]["bytes"] == clip.stat().st_size
        assert original[0]["source_asset_id"] is None
    assert load(folder / "evidence/receipt.json")["body"]["receipt_id"] == row["receipt"]
    assert load(folder / "evidence/binding.json")["order_id"] == "O-2601"
    assert load(folder / "evidence/trace.json")["imported"]["attempt"] == row["attempt"]
    assert not report["production_open"] and not report["field_signed"]


@pytest.mark.parametrize(
    "name",
    [
        "clips/top.ts",
        "clips/side.ts",
        "scan.json",
        "evidence/objects.json",
        "evidence/manifest.json",
        "evidence/lock.png",
        "evidence/terminal.png",
        "evidence/receipt.json",
        "evidence/trace.json",
        "evidence/binding.json",
        "evidence/trial.json",
        "evidence/receipt-key.json",
    ],
)
def test_live_corrupt_evidence_blocks_reopen_before_discovery(tmp_path, sample, name, monkeypatch):
    source, pin, entry = sample
    home = shutil.copytree(source, tmp_path / "copy")
    path = home / "attempts" / entry["attempt"] / name
    raw = path.read_bytes()
    path.write_bytes(bytes([raw[0] ^ 4]) + raw[1:])
    with pytest.raises(ValueError):
        verify_run(home, pin)
    monkeypatch.setattr(live_service.Devices, "poll", lambda *a, **kw: pytest.fail("monitor started early"))
    with pytest.raises(ValueError), Service(home):
        pytest.fail("tampered evidence accepted")


def test_live_restart_replays_closed_command_without_camera_or_new_receipt(tmp_path, monkeypatch, sample):
    source, _, row = sample
    home = shutil.copytree(source, tmp_path / "copy")
    monkeypatch.setattr(field_station, "sample", lambda *a, **kw: pytest.fail("new recording"))
    monkeypatch.setattr(live_lane, "bind", lambda *a: pytest.fail("new evidence"))
    with Service(home) as service:
        assert service.submit(row["attempt"], boot=1, epoch=0) == row
    final = verify_run(home, service.pin)
    assert final["boot"] == 2 and final["attempts"] == 1 and final["rows"] == [row]


@pytest.mark.parametrize("scenario", ["WRONG_DEVICE", "CAMERA_SWAP", "DUPLICATE", "DISCONNECT"])
def test_live_monitor_rejects_offline_work_and_resumes_with_new_epoch(tmp_path, scenario):
    with Service(tmp_path / "home") as svc:
        before = svc.wait()
        svc.simulate(scenario)
        down = svc.wait(False, timeout=5)
        assert not down["ready"] and down["issues"]
        with pytest.raises(ValueError, match="DEVICE_CHANGED"):
            svc.submit(uuid4().hex, boot=before["boot"], epoch=down["epoch"])
        assert not svc.journal.requests
        svc.simulate("NORMAL")
        recovered = svc.wait(timeout=6)
        assert recovered["epoch"] > before["epoch"] and recovered["recoveries"] == 1


@pytest.mark.parametrize(
    "stage", ["space", "missing", "reader", "time", "failed", "epoch", "cancel", "during"]
)
def test_live_blocks_job_at_each_boundary(tmp_path, monkeypatch, stage):
    home = tmp_path / "home"
    calls = []

    def submit(*a):
        calls.append("bind")
        return dict(passed=False, issues=["TEST_PROOF"])

    def acquire(r, folder, *a, **kw):
        if stage == "reader":
            raise OSError("private-device")
        r["scanned"] = True
        r["scan_at"] = r["started"] if stage != "time" else "2020-01-01T00:00:00Z"
        field_record.store(folder / "scan.json", dict(attempt=r["attempt"], at=r["scan_at"]))
        r["serial"] = dict(parcel={"scan_to_lock_ms": 100})
        r["camera"] = dict(
            streams=[dict(received_ms=1, last_received_ms=80 if stage == "missing" else 200)]
        )
        if stage == "epoch":
            service.devices.fault("DISCONNECT")
        if stage == "cancel":
            service.stop()
        if stage == "during":
            service.stop()
            raise OSError("private-device")

    monkeypatch.setattr(field_station, "sample", acquire)
    monkeypatch.setattr(live_lane, "bind", submit)
    with Service(home) as service:
        if stage == "space":
            monkeypatch.setattr(live_service.shutil, "disk_usage", lambda p: SimpleNamespace(free=10))
            with pytest.raises(ValueError, match="DISK_LOW"):
                next_parcel(service)
            assert not service.journal.requests
            return
        item = next_parcel(service)
        assert item["state"] == "BLOCKED"
        assert (
            item["reason"]
            == dict(
                missing="WEIGHT_OUTSIDE_VIDEO",
                reader="LOCAL_IO",
                time="CLOCK_REVERSED",
                failed="BIND_FAILED",
                epoch="DEVICE_CHANGED",
                cancel="STOP_REQUESTED",
                during="LOCAL_IO",
            )[stage]
        )
    assert calls == (["bind"] if stage == "failed" else [])
    assert verify_run(home, service.pin)["blocked"] == 1
    assert "private-device" not in (home / "attempts" / item["attempt"] / "attempt.json").read_text("utf8")


@pytest.mark.parametrize("change", ["extra", "missing", "altered"])
def test_live_blocked_scan_must_match_signed_attempt(tmp_path, change):
    home = tmp_path / "bench"
    with Service(home) as svc:
        row = next_parcel(
            svc, **({"fault": "SCAN_DISCONNECT"} if change == "extra" else {"visual": "FRAME_GAP"})
        )
    assert row["state"] == "BLOCKED"
    assert verify_run(home, svc.pin)["blocked"] == 1
    scan = home / "attempts" / row["attempt"] / "scan.json"
    if change == "missing":
        scan.rename(tmp_path / "removed.json")
    elif change == "extra":
        field_record.store(scan, dict(attempt=row["attempt"], at=row["at"]))
    else:
        scan.write_bytes(scan.read_bytes() + b" ")
    with pytest.raises(ValueError):
        verify_run(home, svc.pin)
    with pytest.raises(ValueError), Service(home):
        pytest.fail("inconsistent blocked scan accepted")


def test_live_db_write_failure_preserves_uncertain_state(tmp_path, monkeypatch):
    home = tmp_path / "home"
    append = Journal.append

    def fail(self, kind, **body):
        if kind == "FINISH":
            raise OSError("no space")
        return append(self, kind, **body)

    with pytest.raises(OSError), Service(home) as service:
        monkeypatch.setattr(Journal, "append", fail)
        next_parcel(service, fault="SCALE_DRIFT")
    assert not (home / "summary.json").exists()
    monkeypatch.undo()
    with Service(home) as second:
        assert second.status()["hold"] and second.journal.summary()["interrupted"] == 1
        with pytest.raises(ValueError, match="REVIEW_REQUIRED"):
            next_parcel(second, fault="SCALE_DRIFT")


@pytest.mark.parametrize(
    "cmd",
    [
        ["serve"],
        ["verify"],
        ["demo", "--serial", "missing.json"],
        ["serve", "--seconds", "300"],
        ["demo", "--sha256", "123"],
        ["demo", "--seconds", "-1"],
        ["demo", "--seconds", "86401"],
    ],
)
def test_live_cli_unsupported_modes_open_nothing(tmp_path, monkeypatch, cmd):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["live", *cmd])
    assert live.main() == 2
    assert not list(tmp_path.iterdir())


def test_live_cli_verifies_supplied_pin_and_rejects_another(sample, monkeypatch):
    home, pin, _ = sample
    for expected, key in ((0, pin), (2, "1" * 64)):
        monkeypatch.setattr(sys, "argv", ["live", "verify", "--home", str(home), "--sha256", key])
        assert live.main() == expected


def test_live_foreground_cli_does_not_start_capture_at_boot(tmp_path, monkeypatch):
    home = tmp_path / "run"
    cmds = iter(["status", "device WRONG_DEVICE", "start invalid", "status", "stop"])
    monkeypatch.setattr("builtins.input", lambda _: next(cmds))
    monkeypatch.setattr(sys, "argv", ["live", "serve", "--home", str(home)])
    assert live.main() == 0
    assert load(home / "summary.json")["report"]["attempts"] == 0


def test_live_scene_capture_permissions(tmp_path, monkeypatch):
    from tests.field_serial import profile

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(live_service.Devices, "_identity", lambda self, scenario: ("COM1", "COM2"))
    monkeypatch.setattr(field_station, "sample", lambda *args, **kwargs: pytest.fail("unexpected capture"))
    with Service(tmp_path / "cfg", serial=profile()) as service:
        with pytest.raises(ValueError, match="OPERATOR_CANCELLED"):
            next_parcel(service, prompt=lambda _: False)
        with pytest.raises(ValueError, match="SIMULATION_ONLY"):
            service.simulate("NORMAL")
        assert not service.journal.requests


def test_live_mixed_serial_reserves_twenty_seconds_simulated_video(tmp_path, monkeypatch):
    def capture(*a, **kw):
        assert kw["simulated_seconds"] == 20 and kw["scan_ns"] == 101
        return dict(passed=False, issues=["CAMERA_CHECK"], timing_issues=[])

    def weight(*a, **kw):
        assert kw["on_scan"](101)
        return dict(passed=False, issues=["NO_ZERO"])

    monkeypatch.setattr(field_station.wire, "run_serial", weight)
    monkeypatch.setattr(field_camera, "capture", capture)
    r: dict = dict(
        attempt="1" * 32,
        visual="NORMAL",
        fault="NORMAL",
        issues=[],
        serial_simulated=False,
        camera_simulated=True,
    )
    field_station.sample(r, tmp_path, {}, None, None, original=True)
    assert "CAMERA_CHECK" in r["issues"] and r["scanned"]


@pytest.mark.parametrize("seconds", [True, 1, 5, 30])
def test_live_invalid_simulated_capture_duration(seconds, tmp_path):
    with pytest.raises(ValueError, match="INVALID_SIM_DURATION"):
        field_camera.capture(tmp_path, simulated_seconds=seconds)

"""Isolated station exercise: persistence, crash recovery, cross-ticket and stop conditions."""

import json
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from uuid import uuid4

import pytest

from pilot import rc_capture, rc_service
from pilot.live_service import next_parcel
from pilot.rc_log import SUMMARY, ReturnLog, verify_run
from pilot.rc_service import ReturnService


def current(service, key=None, **changes):
    snapshot = service.wait()
    return service.submit(
        key or uuid4().hex,
        **(dict(boot=snapshot["boot"], epoch=snapshot["epoch"], fault="WRONG_BARCODE") | changes),
    )


@pytest.mark.parametrize(
    "group", ["DISCONNECT", "WRONG_DEVICE", "DUPLICATE", "CAMERA_DISCONNECT", "CAMERA_SWAP"]
)
def test_disconnect_returns_only_to_idle(tmp_path, group):
    with ReturnService(tmp_path) as service:
        initial = service.wait()
        service.simulate(group)
        lost = service.wait(False)
        assert lost["issues"] and lost["epoch"] != initial["epoch"]
        with pytest.raises(ValueError, match="DEVICE_CHANGED"):
            service.submit(uuid4().hex, boot=1, epoch=initial["epoch"])
        service.simulate("NORMAL")
        recovered = service.wait()
        assert (
            recovered["recoveries"] == 1 and not recovered["active"] and recovered["epoch"] > lost["epoch"]
        )
        with pytest.raises(ValueError, match="DEVICE_CHANGED"):
            current(service, epoch=initial["epoch"])
    doc = verify_run(tmp_path, service.pin)
    assert doc["attempts"] == 0 and doc["reconnects_total"] == 1 and doc["fault_observations"]


def test_return_port_swap(tmp_path):
    with ReturnService(tmp_path) as service:
        service.wait()
        service.simulate("PORT_SWAP")
        assert service.wait()["rebinds"] == 1
        assert not service.journal.requests


@pytest.mark.parametrize(
    "parameters,msg",
    [
        ({"boot": 0}, "STALE_BOOT"),
        ({"epoch": 99}, "DEVICE_CHANGED"),
        ({"boot": True}, "BAD_GENERATION"),
        ({"epoch": False}, "BAD_GENERATION"),
        ({"fault": "Invalid"}, "SCENARIO"),
        ({"visual": "x"}, "SCENARIO"),
        ({"package": "x"}, "SCENE"),
        ({"light": "xx"}, "SCENE"),
    ],
)
def test_invalid_submit(tmp_path, parameters, msg):
    with ReturnService(tmp_path) as s:
        with pytest.raises(ValueError, match=msg):
            current(s, **parameters)
        assert not s.journal.requests


@pytest.mark.parametrize("key", ["../a", "IN-9016", "OUT-0081", "A" * 32, "a" * 31, None, "🙂", 0])
def test_attempt_identity(tmp_path, key):
    with ReturnService(tmp_path) as s:
        with pytest.raises(ValueError, match="BAD_COMMAND"):
            s.submit(key, boot=1, epoch=0)


@pytest.mark.parametrize(
    "scenario",
    [
        "WRONG_BARCODE",
        "SCALE_DISCONNECT",
        "SCAN_DISCONNECT",
        "PARCEL_DISCONNECT",
        "OVERLOAD",
        "SCALE_DRIFT",
        "MULTIPLE_SCANS",
    ],
)
def test_repeat_never_rescans(tmp_path, scenario):
    with ReturnService(tmp_path) as s:
        row = next_parcel(s, fault=scenario)
        assert not row["receipt"] and not row["net_g"] and row["state"] == "BLOCKED"
        assert s.submit(row["attempt"], boot=1, epoch=row["epoch"], fault=scenario) == row
        with pytest.raises(ValueError, match="IDEMPOTENCY_CONFLICT"):
            s.submit(row["attempt"], boot=1, epoch=row["epoch"])
    doc = verify_run(tmp_path, s.pin)
    assert doc["attempts"] == doc["blocked"] == 1
    assert bool(doc["hold"]) == (scenario == "PARCEL_DISCONNECT")
    with ReturnService(tmp_path) as restarted:
        assert restarted.submit(row["attempt"], boot=1, epoch=row["epoch"], fault=scenario) == row
        assert len(restarted.journal.requests) == 1
        if doc["hold"]:
            with pytest.raises(ValueError, match="REVIEW_REQUIRED"):
                current(restarted)
            restarted.acknowledge(doc["hold"], "ISOLATED")
    assert verify_run(tmp_path, restarted.pin)["boot"] == 2
    with pytest.raises(ValueError, match="REPORT_MISMATCH"):
        verify_run(tmp_path, s.pin)


def test_no_capture_after_stop(tmp_path):
    with ReturnService(tmp_path) as s:
        s.stop()
        with pytest.raises(ValueError, match="CLOSED"):
            s.submit(uuid4().hex, boot=1, epoch=0)


def test_read_before_resume(tmp_path):
    with ReturnService(tmp_path) as s:
        row = next_parcel(s, visual="FRAME_GAP")
        assert s.status()["hold"] == row["attempt"]
        with pytest.raises(ValueError, match="NO_HOLD"):
            s.acknowledge("1" * 32, "ISOLATED")
        with pytest.raises(ValueError, match="REVIEW_DECISION"):
            s.acknowledge(row["attempt"])
        s.acknowledge(row["attempt"], "ISOLATED")
        with pytest.raises(ValueError, match="NO_HOLD"):
            s.acknowledge(row["attempt"], "ISOLATED")
        assert current(s)["state"] == "BLOCKED"
    d = verify_run(tmp_path, s.pin)
    assert d["reviewed"] == 1 and d["attempts"] == 2 and not d["hold"]


def test_unexpected_binding_is_not_retried(tmp_path, monkeypatch):
    from pilot import rc_business

    calls = []

    def fail(folder, report):
        calls.append(report["attempt"])
        return dict(passed=False, issues=["RC_GATEWAY_TIMEOUT", "FAILED_CUSTODY"])

    monkeypatch.setattr(rc_business, "bind", fail)
    with ReturnService(tmp_path) as s:
        row = next_parcel(s)
        assert row["reason"] == "BIND_FAILED" and s.status()["hold"] == row["attempt"]
        assert next_parcel_replay(s, row) == row
        assert calls == [row["attempt"]]
        assert (
            json.loads((tmp_path / "attempts" / row["attempt"] / "attempt.json").read_bytes())["report"][
                "issues"
            ][-1]
            == "FAILED_CUSTODY"
        )


def next_parcel_replay(service, row):
    return service.submit(row["attempt"], boot=service.journal.boot, epoch=row["epoch"])


def test_disk_low(tmp_path, monkeypatch):
    with ReturnService(tmp_path) as s:

        def full(home):
            raise ValueError("DISK_LOW")

        monkeypatch.setattr(rc_service, "_space", full)
        with pytest.raises(ValueError, match="DISK_LOW"):
            current(s)
        assert not s.journal.pending


def test_locked_when_busy(tmp_path):
    with ReturnService(tmp_path) as s:
        with pytest.raises((RuntimeError, OSError)):
            with ReturnService(tmp_path):
                pytest.fail("second writer")
        with s.job, pytest.raises(ValueError, match="BUSY"):
            current(s)


def test_confirm_before_real_input(tmp_path):
    with pytest.raises(ValueError):
        ReturnService(tmp_path, serial={}, cameras=None)
    with pytest.raises(ValueError):
        ReturnService(tmp_path, serial=None, cameras={})


def test_actual_process_exit_during_capture(tmp_path):
    script = """
from pathlib import Path
from pilot.rc_service import ReturnService
from pilot.live_service import next_parcel
import sys,os
def crash(self,report,folder,prompt):
    (folder/"partial").write_bytes(b"keep until reviewed")
    os._exit(17)
ReturnService._sample=crash
with ReturnService(Path(sys.argv[1])) as s:next_parcel(s)
"""
    proc = subprocess.run([sys.executable, "-B", "-c", script, str(tmp_path)], timeout=90)
    assert proc.returncode == 17
    with ReturnService(tmp_path) as s:
        key = s.status()["hold"]
        assert key and not s.status()["active"]
        assert s.submit(key, boot=1, epoch=0)["state"] == "INTERRUPTED"
        assert (tmp_path / "attempts" / key / "partial").read_bytes() == b"keep until reviewed"
        with pytest.raises(ValueError, match="REVIEW_REQUIRED"):
            current(s)
    assert verify_run(tmp_path, s.pin)["hold"] == key
    with ReturnService(tmp_path) as s2:
        s2.acknowledge(key, "RECONCILED")
        assert current(s2)["reason"] == "SERIAL_CHECK"
    d = verify_run(tmp_path, s2.pin)
    assert not d["hold"] and d["interrupted"] == d["reviewed"] == 1
    (tmp_path / "attempts" / key / "partial").write_bytes(b"changed")
    with pytest.raises(ValueError, match="RESIDUE_CHANGED"):
        verify_run(tmp_path, s2.pin)


@pytest.mark.parametrize(
    "change", ["file", "extra", "truncated", "row", "summary", "journal", "untracked", "other-station"]
)
def test_altered_reports_cannot_resume(tmp_path, change):
    with ReturnService(tmp_path) as s:
        result = current(s)
    base = tmp_path / "attempts"
    folder = base / result["attempt"]
    db = tmp_path / "journal.sqlite3"
    if change == "file":
        (folder / "attempt.json").write_bytes(b"{}")
    if change == "extra":
        (folder / "unlisted").write_bytes(b"x")
    if change in {"row", "truncated"}:
        stmt = (
            "delete from events where seq=(select max(seq) from events)"
            if change == "truncated"
            else "update events set hash='invalid' where seq=2"
        )
        with closing(sqlite3.connect(db)) as c, c:
            c.execute(stmt)
    if change == "summary":
        (tmp_path / SUMMARY).write_bytes(b"{}")
    if change == "journal":
        db.write_bytes(b"bad journal")
    if change == "untracked":
        (base / "foreign").mkdir()
    if change == "other-station":
        (tmp_path / "summary.json").write_bytes(b"{}")
    with pytest.raises((ValueError, sqlite3.Error)):
        ReturnLog(tmp_path)
    with pytest.raises((ValueError, sqlite3.Error)):
        verify_run(tmp_path, s.pin)


def test_concurrent_submit_never_overlaps(tmp_path, monkeypatch):
    started, release = threading.Event(), threading.Event()
    results = []
    original = rc_capture.sample

    def wait(*a, **kw):
        started.set()
        assert release.wait(12)
        return original(*a, **kw)

    monkeypatch.setattr(rc_capture, "sample", wait)
    with ReturnService(tmp_path) as s:
        state = s.wait()
        worker = threading.Thread(target=lambda: results.append(current(s)))
        worker.start()
        try:
            assert started.wait(12)
            with pytest.raises(ValueError, match="BUSY"):
                s.submit(uuid4().hex, boot=state["boot"], epoch=state["epoch"])
            s.stop()
        finally:
            release.set()
            worker.join(30)
        assert len(results) == 1 and results[0]["state"] == "BLOCKED"
    assert verify_run(tmp_path, s.pin)["verified"] == 0

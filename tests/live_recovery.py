"""Crash and restart ST-03 on disposable Windows profiles without any hardware or order binding."""

import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event

import pytest

from core.common import Problem
from pilot import field_serial, field_station, live_log, live_service
from pilot.live_log import Journal, verify_run
from pilot.live_service import Service

ONE = "a" * 32
TWO = "b" * 32
FAULT = "SCAN_DISCONNECT"


def issue(s, attempt=ONE, proof=None, fault=FAULT):
    ticket = proof if proof is not None else s.wait(timeout=12)
    return s.submit(attempt, boot=ticket["boot"], epoch=ticket["epoch"], fault=fault)


def ledger(home):
    with closing(sqlite3.connect(home / "journal.sqlite3")) as conn:
        return [json.loads(row[0]) for row in conn.execute("select data from events order by seq")]


def abrupt(home, boundary):
    # Exiting this subprocess bypasses __exit__, monitor cleanup and file lock release.
    with Service(home) as svc:
        save = svc._save

        def interrupt(kind, **body):
            if kind == "FINISH" and boundary == "RECEIPT":
                assert body["row"]["state"] == "VERIFIED" and body["row"]["receipt"]
                os._exit(81)
            if kind == "FINISH" and boundary == "SIGNED":
                os._exit(81)
            save(kind, **body)
            if kind == boundary:
                os._exit(81)

        svc._save = interrupt
        issue(svc, fault="NORMAL" if boundary == "RECEIPT" else FAULT)


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[2] not in {"START", "SIGNED", "FINISH", "RECEIPT"}:
        raise SystemExit(2)
    abrupt(Path(sys.argv[1]), sys.argv[2])


def crash(home, boundary):
    task = subprocess.run(
        [sys.executable, "-m", "tests.live_recovery", str(home), boundary],
        capture_output=True,
        timeout=180 if boundary == "RECEIPT" else 45,
        check=False,
    )
    assert task.returncode == 81, task.stderr.decode(errors="replace")[-800:]


def test_live_crash_after_successful_receipt_before_finish(tmp_path, monkeypatch):
    home = tmp_path / "receipt"
    crash(home, "RECEIPT")
    folder = home / "attempts" / ONE
    original = (folder / "evidence/receipt.json").read_bytes()
    receipt = json.loads(original)["body"]["receipt_id"]
    report = json.loads((folder / "attempt.json").read_bytes())["report"]
    assert receipt and report["passed"] and report["lane"]["evidence"]["receipt_id"] == receipt
    monkeypatch.setattr(field_station, "sample", lambda *a, **kw: pytest.fail("duplicate capture"))
    with Service(home) as svc:
        assert svc.wait()["hold"] == ONE
        row = issue(svc, fault="NORMAL")
        assert row["state"] == "INTERRUPTED" and not row["receipt"]
        with pytest.raises(ValueError, match="REVIEW_REQUIRED"):
            issue(svc, TWO)
        svc.acknowledge(ONE)
        assert issue(svc, fault="NORMAL") == row
    summary = verify_run(home, svc.pin)
    assert summary["attempts"] == summary["interrupted"] == 1
    assert not summary["verified"] and not summary["hold"]
    assert (folder / "evidence/receipt.json").read_bytes() == original
    assert list((home / "attempts").iterdir()) == [folder]


@pytest.mark.parametrize("boundary", ["START", "SIGNED", "FINISH"])
def test_live_windows_restart_mid_attempt(tmp_path, boundary):
    home = tmp_path / "bench"
    crash(home, boundary)
    packet = home / "attempts" / ONE / "attempt.json"
    sealed = packet.read_bytes() if packet.exists() else None
    assert bool(sealed) == (boundary != "START")
    with Service(home) as svc:
        status = svc.wait(timeout=12)
        assert status["boot"] == 2 and not status["active"]
        current = issue(svc)
        assert current["state"] == ("BLOCKED" if boundary == "FINISH" else "INTERRUPTED")
        assert issue(svc) == current
        assert not current["receipt"]
        if boundary != "FINISH":
            assert status["hold"] == ONE
            with pytest.raises(ValueError, match="REVIEW_REQUIRED"):
                issue(svc, TWO)
            with pytest.raises(ValueError, match="NO_HOLD"):
                svc.acknowledge(TWO)
            assert svc.status()["hold"] == ONE
        else:
            assert not status["hold"]
    first = verify_run(home, svc.pin)
    assert first["attempts"] == 1 and first["interrupted"] == int(boundary != "FINISH")
    with Service(home) as svc:
        assert svc.status()["hold"] == first["hold"]
        if first["hold"]:
            svc.acknowledge(ONE)
            with pytest.raises(ValueError, match="NO_HOLD"):
                svc.acknowledge(ONE)
        assert issue(svc, TWO)["state"] == "BLOCKED"
    final = verify_run(home, svc.pin)
    assert final["boot"] == 3 and final["attempts"] == 2
    assert final["verified"] == 0 and final["interrupted"] + final["blocked"] == 2
    assert final["hold"] == ""
    assert sealed == (packet.read_bytes() if packet.exists() else None)
    commands = [e["kind"] for e in ledger(home)]
    assert commands.count("START") == commands.count("FINISH") == 2
    assert commands.count("ACK") == int(boundary != "FINISH")


def test_live_repeat_is_lookup_only_after_cold_boot(tmp_path):
    with Service(tmp_path) as svc:
        first = svc.wait()
        expected = issue(svc, proof=first)
        assert expected["state"] == "BLOCKED"
        assert issue(svc, proof=first) == expected
    old_pin = svc.pin
    with Service(tmp_path) as svc:
        repeated = issue(svc, proof=first)
        assert repeated == expected
        repeated["reason"] = "MUTATED"
        assert issue(svc, proof=first) == expected
        with pytest.raises(ValueError, match="IDEMPOTENCY_CONFLICT"):
            issue(svc, proof=first, fault="SCALE_DRIFT")
        with pytest.raises(ValueError, match="STALE_BOOT"):
            issue(svc, TWO, first)
    assert verify_run(tmp_path, svc.pin)["rows"] == [expected]
    with pytest.raises(ValueError):
        verify_run(tmp_path, old_pin)
    assert len([r for r in ledger(tmp_path) if r["kind"] == "START"]) == 1


def test_live_old_epoch_cannot_submit_after_rebind(tmp_path):
    with Service(tmp_path) as svc:
        first = svc.wait()
        svc.simulate("PORT_SWAP")
        ready = svc.wait()
        assert ready["epoch"] != first["epoch"] and ready["rebinds"] == 1
        with pytest.raises(ValueError, match="DEVICE_CHANGED"):
            issue(svc, proof=first)
        assert not svc.journal.requests
        assert issue(svc, proof=ready)["state"] == "BLOCKED"
    assert verify_run(tmp_path, svc.pin)["attempts"] == 1


def test_live_changed_profile_rejected_before_monitor_start(tmp_path, monkeypatch):
    bench = tmp_path / "bench"
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "profile"))

    def forbidden():
        pytest.fail("unexpected hardware discovery")

    monkeypatch.setattr(field_serial, "list_devices", forbidden)
    with Service(bench) as svc:
        svc.wait()
    before = ledger(bench)
    changed = Service(
        bench,
        serial=dict(
            protocol=field_serial.ASCII,
            scanner=dict(vid=10, pid=20, serial="TEST-SCANNER"),
            scale=dict(vid=10, pid=25, serial="TEST-SCALE"),
        ),
    )
    with pytest.raises(ValueError, match="CONFIG_CHANGED"):
        with changed:
            pytest.fail("profile changed")
    assert not hasattr(changed, "thread") and ledger(bench) == before
    assert verify_run(bench, svc.pin)["boot"] == 1


@pytest.mark.parametrize(
    "tamper",
    [
        "update events set hash='000' where seq=1",
        "update events set data=x'0a' where seq=2",
        "delete from events where seq=2",
        "delete from events where seq=(select max(seq) from events)",
    ],
)
def test_live_reject_damaged_history_on_restart(tmp_path, tamper):
    with Service(tmp_path) as svc:
        svc.wait()
    with closing(sqlite3.connect(tmp_path / "journal.sqlite3")) as db, db:
        db.execute(tamper)
    with pytest.raises((ValueError, Problem, RuntimeError)):
        verify_run(tmp_path, svc.pin)
    with pytest.raises((ValueError, Problem, RuntimeError)):
        with Service(tmp_path):
            pytest.fail("unverified journal reopened")


@pytest.mark.parametrize("change", ["add", "overwrite", "truncate"])
def test_live_changed_attempt_fails_before_retry(tmp_path, change):
    with pytest.raises((ValueError, Problem)):
        with Service(tmp_path) as svc:
            proof = svc.wait()
            issue(svc, proof=proof)
            folder = tmp_path / "attempts" / ONE
            if change == "add":
                (folder / "clips").mkdir(exist_ok=True)
                (folder / "clips" / "top.ts").write_bytes(b"unexpected")
            else:
                packet = folder / "attempt.json"
                packet.write_bytes(b"{}" if change == "overwrite" else b"")
            with pytest.raises((ValueError, Problem)):
                issue(svc, proof=proof)
    assert len([r for r in ledger(tmp_path) if r["kind"] == "START"]) == 1
    with pytest.raises((ValueError, Problem)):
        with Service(tmp_path):
            pytest.fail("changed attempt reopened")


def test_live_idle_stop_releases_lock_and_thread(tmp_path):
    with Service(tmp_path) as svc:
        ready = svc.wait()
        svc.stop()
        svc.stop()
        assert svc.status()["stopped"]
        with pytest.raises(ValueError, match="CLOSED"):
            issue(svc, proof=ready)
    assert not svc.thread.is_alive()
    info = verify_run(tmp_path, svc.pin)
    assert info["state"] == "STOPPED" and info["attempts"] == 0
    assert info["rows"] == [] and info["boot"] == 1 and info["recoveries"] == 0
    with Service(tmp_path) as again:
        assert again.wait()["boot"] == 2
    assert verify_run(tmp_path, again.pin)["state"] == "STOPPED"


def test_live_dual_writer_exclusion(tmp_path):
    with Service(tmp_path) as svc:
        svc.wait()
        with pytest.raises(RuntimeError):
            with Service(tmp_path):
                pytest.fail("concurrent writer")
        assert issue(svc)["state"] == "BLOCKED"
    assert verify_run(tmp_path, svc.pin)["boot"] == 1


def test_live_two_command_race(tmp_path, monkeypatch):
    enter, release = Event(), Event()
    sample = field_station.sample

    def paused(*args, **kwargs):
        enter.set()
        if not release.wait(8):
            raise TimeoutError
        return sample(*args, **kwargs)

    monkeypatch.setattr(field_station, "sample", paused)
    with Service(tmp_path) as svc, ThreadPoolExecutor(max_workers=2) as pool:
        ready = svc.wait()
        job = pool.submit(issue, svc, ONE, ready)
        try:
            assert enter.wait(5)
            assert svc.status()["active"] == ONE
            for attempt in (ONE, TWO):
                with pytest.raises(ValueError, match="BUSY"):
                    issue(svc, attempt, ready)
        finally:
            release.set()
        result = job.result(timeout=10)
        assert result["state"] == "BLOCKED"
        assert issue(svc, proof=ready) == result
    assert verify_run(tmp_path, svc.pin)["attempts"] == 1


def test_live_last_12_signed_rows_and_cumulative_totals(tmp_path, monkeypatch):
    # Simulate a short bench poll interval only. The status and journal are unmodified.
    from pilot import live_devices

    monkeypatch.setattr(live_service, "INTERVAL", 0.01)
    monkeypatch.setattr(live_devices, "FIRST_RETRY_MS", 10)
    monkeypatch.setattr(live_devices, "VERIFY_MS", 10)
    rows = []
    with Service(tmp_path) as svc:
        for i in range(14):
            rows.append(issue(svc, f"{i:032x}"))
        assert svc.wait()["recoveries"] == 14
    summary = verify_run(tmp_path, svc.pin)
    assert summary["attempts"] == summary["blocked"] == 14 and summary["recoveries"] == 14
    assert summary["rows"] == rows[-12:][::-1]
    assert summary["events"] == len(ledger(tmp_path))
    assert summary["elapsed_ms"] >= 0 and summary["polls"] >= 28
    assert summary["simulated"] and not summary["production_open"] and not summary["field_signed"]
    with Service(tmp_path) as svc:
        assert svc.wait()["boot"] == 2
    summary = verify_run(tmp_path, svc.pin)
    assert summary["attempts"] == 14 and summary["rows"] == rows[-12:][::-1]
    assert summary["recoveries"] == 0


def test_live_summary_must_match_ledger_even_when_resigned(tmp_path):
    with Service(tmp_path) as svc:
        issue(svc)
    summary = verify_run(tmp_path, svc.pin)
    summary.update(attempts=0, blocked=0, rows=[])
    other = live_log.publish(tmp_path / "summary.json", summary)
    with pytest.raises(ValueError, match="SUMMARY_CHANGED"):
        verify_run(tmp_path, other)


def test_live_stale_writer_fails_without_adding_orphan(tmp_path):
    with Service(tmp_path) as svc:
        svc.wait()
        before = Journal(tmp_path)
        issue(svc)
        with pytest.raises(ValueError, match="STALE_WRITER"):
            before.append("MONITOR", state="OFFLINE", polls=99, elapsed_ms=999999, epoch=1, issues=[])
    assert verify_run(tmp_path, svc.pin)["attempts"] == 1


@pytest.mark.parametrize("kind", ["START", "MONITOR", "BOOT"])
def test_live_durable_epoch_and_profile_guards(tmp_path, kind):
    j = Journal(tmp_path, fresh=True)
    j.start("3" * 64, dict(serial_simulated=True, camera_simulated=True))
    j.append("MONITOR", state="READY", polls=2, elapsed_ms=300, epoch=4, issues=[])
    before = ledger(tmp_path)
    with pytest.raises(ValueError):
        if kind == "START":
            j.append("START", attempt=ONE, profile=j.profile, request="2" * 64, boot=j.boot, epoch=3)
        elif kind == "MONITOR":
            j.append("MONITOR", state="READY", polls=3, elapsed_ms=400, epoch=3, issues=[])
        else:
            j.append("BOOT", profile=j.profile, flags=dict(serial_simulated=False, camera_simulated=True))
    assert ledger(tmp_path) == before and j.epoch == 4 and not j.pending
    assert Journal(tmp_path).summary("audit") == j.summary("audit")


def test_live_orphan_attempt_directory_is_not_silently_ignored(tmp_path):
    with Service(tmp_path) as svc:
        svc.wait()
    orphan = tmp_path / "attempts" / TWO
    orphan.mkdir()
    (orphan / "unexpected").write_bytes(b"orphan")
    with pytest.raises(ValueError, match="UNTRACKED_ATTEMPT"):
        with Service(tmp_path):
            pytest.fail("unknown attempt accepted")
    assert (orphan / "unexpected").read_bytes() == b"orphan"


def test_live_stop_at_capture_boundary_never_opens_the_reader(tmp_path, monkeypatch):
    with Service(tmp_path) as svc:
        ticket = svc.wait()
        pause = svc.devices.pause

        def stop_during_pause():
            svc.stop()
            return pause()

        def forbidden(*args, **kwargs):
            pytest.fail("capture started after stop")

        monkeypatch.setattr(svc.devices, "pause", stop_during_pause)
        monkeypatch.setattr(field_station, "sample", forbidden)
        outcome = issue(svc, proof=ticket)
        assert outcome["state"] == "BLOCKED" and outcome["reason"] == "STOP_REQUESTED"
    info = verify_run(tmp_path, svc.pin)
    assert info["blocked"] == 1 and info["verified"] == 0 and not info["hold"]


def test_live_outdated_summary_unusable_while_restarted(tmp_path):
    with Service(tmp_path) as svc:
        svc.wait()
    with Service(tmp_path) as after:
        after.wait()
        with pytest.raises(ValueError):
            verify_run(tmp_path, svc.pin)
    assert verify_run(tmp_path, after.pin)["boot"] == 2


@pytest.mark.parametrize("boot,epoch", [(True, 0), (1, False), (1, 1.0)])
def test_live_generations_must_be_integer(tmp_path, boot, epoch):
    with Service(tmp_path) as svc:
        with pytest.raises(ValueError, match="BAD_GENERATION"):
            svc.submit(ONE, boot=boot, epoch=epoch, fault=FAULT)
        assert not svc.journal.requests

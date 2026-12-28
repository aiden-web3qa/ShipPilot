"""The station status link is optional, private and independent of media capture."""

import json
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.common import now, utc
from pilot import fleet_link as link
from pilot import persist_archive as archive
from pilot.live_log import verify_run
from pilot.live_service import Service


@pytest.fixture
def source(tmp_path):
    home = tmp_path / "station"
    home.mkdir()
    data = dict(
        state="READY",
        boot=1,
        epoch=7,
        serial_simulated=True,
        camera_simulated=False,
        active="private-label",
        hold="private-hold",
        last=["private-order"],
        issues=["private-driver"],
        stopped=False,
    )
    service = SimpleNamespace(status=lambda: data.copy(), home=home)
    return service, tmp_path / "link", data


def get_packet(folder):
    return archive.read(folder / link.STATUS, (folder / link.KEY).read_bytes(), link.CONTEXT)


def store(folder, packet):
    archive.store(folder / link.STATUS, (folder / link.KEY).read_bytes(), link.CONTEXT, packet)


def unavailable(folder):
    result = link.read_status(folder)
    assert result["state"] == "UNAVAILABLE" and set(result) == link.FIELDS
    assert not any(v for k, v in result.items() if k != "state")


def wait_for(folder, predicate):
    until = time.monotonic() + 15
    while time.monotonic() < until:
        row = link.read_status(folder)
        if predicate(row):
            return row
        time.sleep(0.03)
    pytest.fail("no matching heartbeat")


def test_link_real_foreground_simulation(tmp_path, monkeypatch):
    home = tmp_path / "real-service"
    folder = tmp_path / "standalone-link"
    assert link.INTERVAL == 2
    monkeypatch.setattr(link, "INTERVAL", 0.12)
    with Service(home) as svc:
        initial = svc.wait()
        with link.publish(svc, folder):
            ready = wait_for(folder, lambda s: s["state"] == "READY")
            assert ready["boot"] == initial["boot"] and ready["epoch"] == initial["epoch"]
            assert ready["serial_simulated"] and ready["camera_simulated"]
            assert not ready["hold"] and not ready["busy"]
            svc.simulate("DISCONNECT")
            svc.wait(False)
            lost = wait_for(folder, lambda s: s["state"] == "OFFLINE")
            svc.simulate("NORMAL")
            svc.wait()
            back = wait_for(folder, lambda s: s["state"] == "READY" and s["epoch"] > lost["epoch"])
            assert ready["seq"] < lost["seq"] < back["seq"]
        assert link.read_status(folder)["state"] == "STOPPED"
        assert not any(t.name == "ST03-status" for t in threading.enumerate())
    assert verify_run(home, svc.pin)["attempts"] == 0


def test_link_minimal_private_projection(source):
    service, folder, _ = source
    with link.publish(service, folder):
        status = link.read_status(folder)
        assert status["state"] == "READY" and status["busy"] and status["hold"]
        assert status["serial_simulated"] and not status["camera_simulated"]
        assert status["free_mb"] > 0 and status["seq"] == status["boot"] == 1 and status["epoch"] == 7
        assert set(status) == link.FIELDS and get_packet(folder) == status
        assert "private-" not in json.dumps(status) and str(service.home) not in str(status)
        assert b"READY" not in (folder / link.STATUS).read_bytes()
    assert {f.name for f in folder.iterdir()} == {link.LOCK, link.KEY, link.STATUS}


def test_link_disabled_never_opens_files(source):
    service, folder, _ = source
    service.status = lambda: pytest.fail("disabled")
    with link.publish(service, None):
        pass
    unavailable(folder)
    assert not folder.exists()


def test_link_single_writer_with_monotone_sequence(source):
    service, folder, _ = source
    with link.publish(service, folder):
        original = (folder / link.KEY).read_bytes()
        with pytest.raises(RuntimeError), link.publish(service, folder):
            pytest.fail("second writer")
    first = link.read_status(folder)
    assert first["state"] == "STOPPED"
    with link.publish(service, folder):
        other = link.read_status(folder)
        assert other["seq"] > first["seq"]
        assert (folder / link.KEY).read_bytes() == original


@pytest.mark.parametrize(
    "path", ["relative", r"\\server\share\st03", r"\\?\C:\private\link", r"\\.\C:\private\link"]
)
def test_link_nonlocal_or_relative_rejected_before_io(source, path, monkeypatch):
    service, _, _ = source
    monkeypatch.setattr(link, "location", lambda _: pytest.fail("unexpected path lookup"))
    folder = Path(path)
    unavailable(folder)
    with pytest.raises(ValueError), link.publish(service, folder):
        pytest.fail("unsafe path")


@pytest.mark.parametrize("target", ["same", "child", "parent", "indirect", "mixed"])
def test_link_must_be_dedicated_and_disjoint(source, target):
    service, folder, _ = source
    folder.mkdir()
    foreign = folder / "business.sqlite3"
    foreign.write_bytes(b"unchanged")
    attempt = {
        "same": service.home,
        "child": service.home / "status",
        "parent": service.home.parent,
        "indirect": folder / ".." / "new",
        "mixed": folder,
    }[target]
    with pytest.raises(ValueError), link.publish(service, attempt):
        pytest.fail("unsafe destination")
    assert foreign.read_bytes() == b"unchanged" and not (attempt / link.KEY).exists()
    assert not (folder / link.LOCK).exists()


@pytest.mark.parametrize(
    "delta,expected",
    [(-1, "UNAVAILABLE"), (0, "READY"), (9999, "READY"), (10000, "STALE"), (11000, "STALE")],
)
def test_link_timestamp_boundaries(source, delta, expected):
    service, folder, _ = source
    with link.publish(service, folder):
        stamp = datetime.fromisoformat(get_packet(folder)["at"])
        assert link.read_status(folder, stamp + timedelta(milliseconds=delta))["state"] == expected


def test_link_clock_is_measured_after_read(source, monkeypatch):
    service, folder, _ = source
    with link.publish(service, folder):
        order = []
        raw = archive.read

        def observe(*args):
            order.append("read")
            return raw(*args)

        def clock():
            order.append("now")
            return now()

        monkeypatch.setattr(archive, "read", observe)
        monkeypatch.setattr(link, "now", clock)
        assert link.read_status(folder)["state"] == "READY" and order == ["read", "now"]


@pytest.mark.parametrize(
    "key,value",
    [
        ("at", "bad"),
        ("at", "2026-10-10T10:10:10"),
        ("seq", 0),
        ("seq", True),
        ("boot", 0),
        ("epoch", -1),
        ("free_mb", 2**53),
        ("hold", 1),
        ("busy", "false"),
        ("camera_simulated", 0),
        ("state", "STALE"),
        ("state", "UNAVAILABLE"),
        ("ticket", "private-label"),
    ],
)
def test_link_rejects_malformed_signed_packet(source, key, value):
    service, folder, _ = source
    with link.publish(service, folder):
        pass
    packet = get_packet(folder)
    packet[key] = value
    store(folder, packet)
    unavailable(folder)


@pytest.mark.parametrize(
    "fault", ["unknown", "wrong_key", "tampered", "large", "directory", "removed", "future"]
)
def test_link_invalid_directory_or_ciphertext(source, fault):
    service, folder, _ = source
    with link.publish(service, folder):
        pass
    path = folder / link.STATUS
    if fault == "unknown":
        (folder / "note").write_text("foreign")
    elif fault == "wrong_key":
        (folder / link.KEY).write_bytes(b"x" * 32)
    elif fault == "tampered":
        raw = path.read_bytes()
        path.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
    elif fault == "large":
        path.write_bytes(b"x" * 4097)
    elif fault == "directory":
        path.rename(folder.parent / "removed")
        path.mkdir()
    elif fault == "removed":
        (folder / link.KEY).rename(folder.parent / "removed-key")
    else:
        store(folder, dict(get_packet(folder), at=utc(now() + timedelta(minutes=5))))
    unavailable(folder)
    with pytest.raises(ValueError), link.publish(service, folder):
        pytest.fail("untrusted record replaced")


def test_link_rejects_file_hard_links(source):
    service, folder, _ = source
    with link.publish(service, folder):
        pass
    (folder.parent / "foreign").hardlink_to(folder / link.KEY)
    unavailable(folder)


def test_link_transient_io_failure_retries_without_interrupting_service(source, monkeypatch):
    service, folder, data = source
    raw = archive.store
    failed = threading.Event()

    def deny(*args):
        failed.set()
        raise OSError("private-folder")

    monkeypatch.setattr(link, "INTERVAL", 0.12)
    monkeypatch.setattr(archive, "store", deny)
    with link.publish(service, folder):
        assert failed.is_set()
        unavailable(folder)
        data["state"] = "OFFLINE"
        monkeypatch.setattr(archive, "store", raw)
        wait_for(folder, lambda s: s["state"] == "OFFLINE")
    assert link.read_status(folder)["state"] == "STOPPED"


def test_link_body_exception_propagates_and_final_status_is_stopped(source):
    service, folder, _ = source
    with pytest.raises(RuntimeError, match="interrupted"), link.publish(service, folder):
        raise RuntimeError("interrupted")
    assert link.read_status(folder)["state"] == "STOPPED"

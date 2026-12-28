"""Opt-in ST-03 status link. Only local users trusted with this folder may share it.

An authenticated record detects damage and key mismatches. The directory owner
controls both files and must therefore protect the directory itself. No file
from this link ever becomes a service command, order or acknowledgement.
"""

import secrets
import shutil
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from core.common import now, utc
from pilot import persist_archive as archive
from pilot.live_log import location, safe
from pilot.persist_service import locked

INTERVAL = 2
MAX_AGE = timedelta(seconds=10)
CONTEXT = "ST-03/fleet-status/1"
KEY, STATUS, LOCK = "fleet.key", "fleet.bin", "identity.lock"
STATES = ("READY", "STARTING", "OFFLINE", "PAUSED", "STOPPED", "VERIFYING")
NUMBERS = ("seq", "boot", "epoch", "free_mb")
FLAGS = ("busy", "hold", "serial_simulated", "camera_simulated")
FIELDS = {"at", "state", *NUMBERS, *FLAGS}


def _private(folder):
    # Reject UNC, device namespaces, alternate streams and aliases before
    # filesystem access. Check resolved drives too, including mapped shares.
    if (
        not isinstance(folder, Path)
        or not folder.is_absolute()
        or folder.drive.startswith("\\")
        or folder == folder.parent
        or any(":" in name or name.endswith((".", " ")) for name in folder.parts[1:])
    ):
        raise ValueError("LINK_DIRECTORY")
    root = location(folder)
    actual = root.resolve()
    if actual.drive.startswith("\\") or actual != root or (root.exists() and not root.is_dir()):
        raise ValueError("LINK_DIRECTORY")
    return root


def _files(folder):
    # Atomic replacement briefly adds one temporary file. Retry a racing
    # directory scan rather than treating it as a healthy permanent extra.
    for attempt in range(4):
        present = set()
        transient = False
        for path in folder.iterdir():
            if path.name not in (KEY, STATUS, LOCK):
                if path.name.startswith(".") and path.name.endswith(".part") and attempt < 3:
                    transient = True
                    break
                raise ValueError("LINK_DIRECTORY")
            info = safe(path).stat()
            if not path.is_file() or info.st_nlink != 1:
                raise ValueError("LINK_FILE")
            if (
                (path.name == KEY and info.st_size != 32)
                or (path.name == STATUS and not 28 < info.st_size <= 4096)
                or (path.name == LOCK and info.st_size != 0)
            ):
                raise ValueError("LINK_FILE")
            present.add(path.name)
        if not transient:
            return present
        time.sleep(0.01)
    raise ValueError("LINK_DIRECTORY")


def _validate(packet):
    if not (
        isinstance(packet, dict)
        and packet.keys() == FIELDS
        and packet["state"] in STATES
        and all(type(packet[k]) is bool for k in FLAGS)
        and all(type(packet[k]) is int and 0 <= packet[k] < 2**53 for k in NUMBERS)
        and packet["seq"]
        and packet["boot"]
    ):
        raise ValueError("LINK_FIELDS")
    stamp = datetime.fromisoformat(packet["at"])
    if stamp.tzinfo is None or utc(stamp) != packet["at"]:
        raise ValueError("LINK_TIME")
    return stamp


def read_status(folder, stamp=None):
    """Return only validated values. Read the reference clock after atomic replacement."""
    try:
        root = _private(folder)
        if _files(root) != {LOCK, KEY, STATUS}:
            raise ValueError("LINK_INCOMPLETE")
        packet = archive.read(root / STATUS, (root / KEY).read_bytes(), CONTEXT)
        sampled = _validate(packet)
        age = (now() if stamp is None else stamp) - sampled
        if age < timedelta(0):
            raise ValueError("LINK_CLOCK")
        if age >= MAX_AGE:
            packet["state"] = "STALE"
        return packet
    except Exception:
        return unavailable()


def unavailable():
    return dict(at="", state="UNAVAILABLE", **dict.fromkeys(FLAGS, False), **dict.fromkeys(NUMBERS, 0))


def _packet(service, seq, final):
    view = service.status()
    state = "STOPPED" if final or view["stopped"] else view["state"]
    result = dict(
        at=utc(now()),
        state=state,
        seq=seq,
        boot=view["boot"],
        epoch=view["epoch"],
        busy=bool(view["active"] or view.get("paused")),
        hold=bool(view["hold"]),
        serial_simulated=view["serial_simulated"],
        camera_simulated=view["camera_simulated"],
        free_mb=shutil.disk_usage(service.home).free // 1_000_000,
    )
    _validate(result)
    return result


def _prepare(root):
    names = _files(root)
    if KEY not in names:
        if names != {LOCK}:
            raise ValueError("LINK_KEY")
        archive.atomic(root / KEY, secrets.token_bytes(32))
    key = (root / KEY).read_bytes()
    seq = 0
    if STATUS in names:
        packet = archive.read(root / STATUS, key, CONTEXT)
        if _validate(packet) > now():
            raise ValueError("LINK_CLOCK")
        seq = packet["seq"]
    return key, seq


@contextmanager
def publish(service, folder):
    """Publish every two seconds while serve is active. No implicit discovery."""
    if folder is None:
        yield
        return
    root = _private(folder)
    home = service.home.resolve()
    if root.is_relative_to(home) or home.is_relative_to(root):
        raise ValueError("LINK_OVERLAP")
    if root.exists():
        _files(root)
    with locked(root):
        try:
            key, seq = _prepare(root)
        except Exception as exc:
            raise ValueError("LINK_SETUP") from exc
        done = threading.Event()

        def update(final=False):
            nonlocal seq
            try:
                if LOCK not in _files(_private(root)) or (root / KEY).read_bytes() != key:
                    return
                archive.store(root / STATUS, key, CONTEXT, _packet(service, seq + 1, final))
                seq += 1
            except Exception:
                # An unavailable status channel must not stop a capture or
                # refresh its last known timestamp. The reader ages it out.
                return

        def broadcast():
            while not done.wait(INTERVAL):
                update()

        update()
        thread = threading.Thread(target=broadcast, name="ST03-status", daemon=True)
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join()
            update(final=True)

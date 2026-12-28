import json
import os
import shutil
import tempfile
from pathlib import Path

from edge.devices.scanner import Scanner
from edge.media.capture import record_trial
from edge.scale.parser import Parser, frame

CONFIG = json.loads((Path(__file__).resolve().parents[2] / "config/sites/devices.json").read_text("utf8"))


class Owner:
    def __init__(self, path):
        self.file = path.open("a+b")
        try:
            self.file.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined]
        except OSError as e:
            self.file.close()
            raise RuntimeError("station already owned") from e

    def close(self):
        self.file.close()


def self_test(root, station, fault):
    desired = CONFIG["stations"][station]
    ports = list(desired.values())
    if fault == "swap":
        ports[0], ports[1] = ports[1], ports[0]
    if fault == "ambiguous":
        ports[1] = ports[0]
    problems = []
    if len(set(ports)) < 4:
        problems.append("CAMERA_ID")
    mapping = {role: ports.index(serial) for role, serial in desired.items() if ports.count(serial) == 1}
    if fault in ("main", "side"):
        problems.append("MISSING_" + fault.upper())
    scanner = Scanner().feed(bytes.fromhex("414230310d0a"))
    if scanner != ["AB01"] or fault == "gun":
        problems.append("SCANNER")
    reads = [r.mg for r in Parser().feed(frame(0, "0") + frame(1, "500" if fault != "scale" else "499"))]
    if reads != [0, 500000]:
        problems.append("SCALE_CALIBRATION")
    stats = []
    try:
        if fault == "disk" or shutil.disk_usage(root).free < CONFIG["minimum_free_bytes"]:
            raise OSError("STORAGE")
        with tempfile.TemporaryDirectory(dir=root) as wd:
            with (Path(wd) / "probe").open("xb") as f:
                f.write(bytes(16384))
                f.flush()
                os.fsync(f.fileno())
            if not problems:
                stats = record_trial(Path(wd), "A", 2, True)["clips"]
    except OSError:
        problems.append("DISK_OR_CAMERA")
    except (ValueError, RuntimeError):
        problems.append("CODEC")
    return dict(
        issues=problems,
        serials=desired,
        ports=mapping,
        firmware="SIM-1",
        calibration_mg=reads,
        clips=stats,
        scanner=scanner,
    )

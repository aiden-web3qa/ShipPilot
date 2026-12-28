"""One isolated job per original capture. No warehouse order, refund or stock mutation."""

import hashlib
import os
import shutil
import stat
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory

import rfc8785

from core.common import decode, require
from pilot.net_wire import private_path
from pilot.persist_service import locked


def devices(root, station):
    from pilot.rc_station import configs

    return configs(root / "config" / station)


def configured(root, station):
    try:
        devices(root, station)
        return True
    except Exception:
        return False


def inventory(root, station):
    """Enumerate candidates once upon explicit request. Do not open a port or record video."""
    from core.common import now, utc
    from pilot import field_camera, field_serial
    from pilot.live_devices import Devices

    result = dict(at=utc(now()), serial=None, cameras=None, matched=False, acquired=False, issues=[])
    seen = []
    for name, reader in (("serial", field_serial.list_devices), ("cameras", field_camera.list_devices)):
        try:
            values = reader()
            result[name] = len(values)
            seen.append(values)
            if len(values) < 2:
                result["issues"].append("MISSING_" + name.upper())
        except Exception:
            result["issues"].append("INVENTORY_" + name.upper())
    if not configured(root, station):
        result["issues"].append("NO_ROLE_CONFIG")
    elif len(seen) == 2:
        state = Devices(*devices(root, station), probe=lambda: tuple(seen)).poll()
        result["issues"].extend(state["issues"])
        result["matched"] = state["state"] == "VERIFYING" and not result["issues"]
    return result


def stamp(path):
    info = private_path(path).lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, 409, "CHAIN_MEDIA")
    with path.open("rb") as src:
        return dict(bytes=info.st_size, sha256=hashlib.file_digest(src, "sha256").hexdigest())


def index(base, prefix=""):
    files = []
    for entry in sorted(private_path(base).iterdir()):
        private_path(entry)
        if entry.is_dir():
            require(prefix == "" and entry.name in {"clips", "evidence"}, 409, "CHAIN_MEDIA")
            files.extend(index(entry, entry.name + "/"))
        else:
            files.append(dict(name=prefix + entry.name, **stamp(entry)))
    return files


def weights(result):
    return dict(
        goods_g=result["product_g"],
        packaging_g=result["packaging_g"],
        ice_g=result["ice_g"],
        other_g=result["other_g"],
    )


def location(root, row):
    return private_path(root / "jobs" / row["attempt"])


def source(root, row):
    return private_path(location(root, row) / "source" / "attempts" / row["attempt"])


def load(root, row):
    from pilot import live_log, rc_log

    base = source(root, row)
    log = rc_log if row["station"] == "RC-02" else live_log
    log.verify_run(base.parent.parent, row["pin"])
    report = decode((base / "attempt.json").read_bytes())["report"]
    require(
        report["passed"]
        and report["attempt"] == row["attempt"]
        and report["lane"]["evidence"]["receipt_id"] == row["receipt"],
        409,
        "CHAIN_MEDIA",
    )
    return base, report


def capture(root, row, prompt, cancelled):
    from pilot.live_service import Service
    from pilot.rc_service import ReturnService

    returns = row["station"] == "RC-02"
    cls = ReturnService if returns else Service
    real = row["mode"] == "HARDWARE"
    args = devices(root, row["station"]) if real else (None, None)
    home = location(root, row) / "source"
    with cls(home, *args) as service:
        status = service.wait()
        require(not cancelled(), 409, "CANCELLED")
        reply = service.submit(
            row["attempt"], boot=status["boot"], epoch=status["epoch"], prompt=prompt if real else None
        )
    require(reply["state"] == "VERIFIED", 409, reply["reason"] or "CAPTURE_FAILED")
    row.update(receipt=reply["receipt"], pin=service.pin)
    base, report = load(root, row)
    return dict(
        pin=service.pin,
        receipt=reply["receipt"],
        net_g=reply["net_g"],
        gross_g=report["serial"]["locked_g"],
        files=index(base),
        state="CAPTURED" if returns else "REVIEW",
    )


def inspect(root, row, prompt, cancelled):
    from pilot import intake_process

    base, report = load(root, row)
    require(index(base) == row["files"], 409, "CHAIN_MEDIA")
    real = row["mode"] == "HARDWARE"
    serial, cameras = devices(root, row["station"]) if real else (None, None)
    out = location(root, row) / "intake"
    with locked(Path(os.environ["LOCALAPPDATA"]) / "ShipPilotField") if real else nullcontext():
        result = intake_process.run(
            base,
            report,
            out=out,
            serial=serial,
            cameras=cameras,
            condition=row["condition"],
            note=row["note"],
            prompt=prompt if real else None,
            cancelled=cancelled,
            ice_present=row["ice_present"],
            other_present=row["other_present"],
        )
    intake_process.verify(base, report, result, out=out)
    require(result["simulated"] is not real, 409, "CHAIN_MEDIA")
    return dict(
        files=row["files"] + index(out, "intake/"),
        net_g=result["net_g"],
        weights=weights(result),
        state="REVIEW",
        delta_g=result["delta_g"],
        preliminary=dict(condition=result["condition"], note=result["note"]),
    )


META = ("station", "parcel", "attempt", "receipt", "net_g")
CHAIN = META + ("actor", "mode", "condition", "note", "approved_by")


def seal(root, row, hub, node):
    """Deliver the originally reviewed bytes. The receiver independently audits the copy."""
    from pilot import unified_hub

    base, report = load(root, row)
    job = location(root, row)
    entries = index(base)
    if row["station"] == "RC-02":
        from pilot import intake_process

        out = private_path(job / "intake")
        entries.extend(index(out, "intake/"))
        result = decode(private_path(out / "result.json").read_bytes())
        intake_process.verify(base, report, result, out=out)
        require(weights(result) == row["weights"] and result["net_g"] == row["net_g"], 409, "CHAIN_MEDIA")
    require(row["files"] == entries, 409, "CHAIN_MEDIA")
    meta = {key: row[key] for key in META}
    with TemporaryDirectory(dir=job, prefix="send-") as folder:
        package = Path(folder)
        for item in entries:
            name = item["name"]
            target = package / name
            target.parent.mkdir(exist_ok=True)
            original = (job if name.startswith("intake/") else base) / name
            shutil.copyfile(private_path(original), target)
            require(dict(name=name, **stamp(target)) == item, 409, "CHAIN_MEDIA")
        manifest = package / "chain.json"
        manifest.write_bytes(rfc8785.dumps({key: row[key] for key in CHAIN}))
        entries.append(dict(name="chain.json", **stamp(manifest)))
        result = unified_hub.upload(node, package, meta) if node else unified_hub.ingest(hub, package, meta)
        require(
            result["verified"]
            and all(result[k] == v for k, v in meta.items())
            and sorted(result["files"], key=lambda i: i["name"])
            == sorted(entries, key=lambda i: i["name"]),
            409,
            "CHAIN_VERIFY",
        )
    return dict(state="SYNCED", digest=result["digest"], verified_at=result["received_at"])


def local_bytes(root, row, name):
    item = next((item for item in row["files"] if item["name"] == name), None)
    if item is None:
        from core.common import Problem

        raise Problem(404, "CHAIN_NOT_FOUND")
    parent = location(root, row) if name.startswith("intake/") else source(root, row)
    path = private_path(parent / name)
    require(stamp(path) == dict(bytes=item["bytes"], sha256=item["sha256"]), 409, "CHAIN_MEDIA")
    data = path.read_bytes()
    require(hashlib.sha256(data).hexdigest() == item["sha256"], 409, "CHAIN_MEDIA")
    return data

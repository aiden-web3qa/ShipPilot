"""Detached manifest signature and bounded extraction of a fixed payload format."""

import hashlib
import json
import re
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

import rfc8785

from core.common import require


def sha(data):
    return hashlib.sha256(data).hexdigest()


def pack(s, payload, origins, key):
    data = dict(
        snapshot_id=s["snapshot_id"],
        version=1,
        template=s["template"],
        files=[dict(name=n, bytes=len(b), sha256=sha(b), source=origins[n]) for n, b in payload.items()],
    )
    raw = rfc8785.dumps(data)
    buf = BytesIO()
    with ZipFile(buf, "w", ZIP_DEFLATED) as z:
        for n, b in payload.items():
            z.writestr(n, b)
        z.writestr("manifest.json", raw)
        z.writestr("manifest.sig", key.sign(raw))
    result = buf.getvalue()
    verify(result, key.public_key())
    return result


def verify(data, key):
    require(len(data) <= 64 * 1024 * 1024, 422, "ZIP_LIMIT")
    with ZipFile(BytesIO(data)) as z, TemporaryDirectory() as wd:
        names = z.namelist()
        require(
            len(names) <= 64
            and len(names) == len(set(names))
            and sum(x.file_size for x in z.infolist()) <= 64 * 1024 * 1024,
            422,
            "ZIP_CONTENTS",
        )
        for n in names:
            require(
                re.fullmatch(
                    r"(manifest\.(json|sig)|report\.pdf|media/[0-9]{3}\.png|checks/summary\.json)", n
                ),
                422,
                "UNEXPECTED_PATH",
            )
        raw = z.read("manifest.json")
        key.verify(z.read("manifest.sig"), raw)
        m = json.loads(raw)
        wanted = [x["name"] for x in m["files"]]
        require(
            len(wanted) == len(set(wanted))
            and {"report.pdf", "checks/summary.json"} <= set(wanted)
            and set(wanted) == set(names) - {"manifest.json", "manifest.sig"},
            422,
            "UNEXPECTED_FILE",
        )
        for row in m["files"]:
            n = row["name"]
            dest = Path(wd) / n
            dest.parent.mkdir(exist_ok=True)
            dest.write_bytes(z.read(n))
            b = dest.read_bytes()
            require(len(b) == row["bytes"] and sha(b) == row["sha256"], 422, "CHANGED_FILE:" + n)
        return m

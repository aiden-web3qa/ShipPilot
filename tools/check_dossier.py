"""Check a local rehearsal package without extracting any files."""

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

from pilot.dossier_pack import MAX_BYTES, verify


def check(path, fingerprint, expected):
    if not re.fullmatch("[a-f0-9]{64}", fingerprint) or not re.fullmatch("[a-f0-9]{64}", expected):
        raise ValueError("Digest format")
    with path.open("rb") as f:
        raw = f.read(MAX_BYTES + 2 * 1024 * 1024 + 1)
    if len(raw) > MAX_BYTES + 2 * 1024 * 1024 or hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("File mismatch")
    data = verify(raw, fingerprint)
    return dict(
        verified=True,
        simulated=True,
        production_open=False,
        source=data["source"],
        oid=data["oid"],
        cid=data["cid"],
        files=len(data["files"]),
        sha256=expected,
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("path", type=Path)
    p.add_argument("--fingerprint", required=True)
    p.add_argument("--sha256", required=True)
    args = p.parse_args()
    try:
        print(json.dumps(check(args.path, args.fingerprint, args.sha256)))
    except Exception:
        print("校验未通过。请核对包文件、原工位公钥指纹和申诉包摘要。", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

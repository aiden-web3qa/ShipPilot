"""Isolated read-only station queue probe. Never modifies the device database."""

import json
import sqlite3
import sys
from hashlib import sha256
from pathlib import Path


def inspect(path, version):
    c = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        c.execute("pragma query_only=on")
        if (
            c.execute("pragma integrity_check").fetchall() != [("ok",)]
            or c.execute("pragma foreign_key_check").fetchone()
        ):
            raise ValueError("bad snapshot")
        if c.execute("pragma user_version").fetchone() != (12,):
            raise ValueError("unsupported")
        if version == "1.2":
            c.execute("select version from reader_extension limit 1").fetchone()
        hashes = {}
        for table in [
            "event_log",
            "local_weight",
            "sealed_manifest",
            "transfer",
            "local_asset",
            "saved_part",
        ]:
            # Compare canonical ordered bytes for both readers, including event ticks and locked weight.
            statement = "select * from " + table + " order by rowid"
            h = sha256()
            for row in c.execute(statement):
                h.update(repr(row).encode("utf8"))
                h.update(b"\n")
            hashes[table] = h.hexdigest()
        return hashes
    finally:
        c.close()


if __name__ == "__main__":
    if sys.argv[2] == "fail":
        sys.exit(9)
    print(json.dumps(inspect(Path(sys.argv[1]), sys.argv[2])))

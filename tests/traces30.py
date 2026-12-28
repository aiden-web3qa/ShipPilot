import json
import os
from pathlib import Path


def save(name, data):
    if dest := os.getenv("P1_REPORT_30"):
        root = Path(dest)
        root.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(
            data
            if isinstance(data, bytes)
            else (json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n").encode()
        )

"""Log only the demo identifiers, states and selected snapshots for --reports."""

import json
import os
from pathlib import Path


def save(name, value):
    root = os.getenv("P1_REPORT_24")
    if root:
        (Path(root) / f"{name}.json").write_text(
            json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n", "utf8"
        )


def trace(who, path, body, response):
    data = response.json()
    root = os.getenv("P1_REPORT_24")
    if root:
        keys = (
            "code",
            "state",
            "version",
            "case_version",
            "mapping_version",
            "intake_id",
            "inspect_id",
            "status",
            "binding_request_id",
            "work_id",
            "eval_id",
            "round_no",
            "valid",
            "return_id",
            "evidence_id",
            "permit_id",
        )
        record = dict(
            actor=who,
            method=response.request.method,
            path=path,
            http=response.status_code,
            submitted={k: body[k] for k in (*keys, "action", "input_version") if k in body},
            result={k: data[k] for k in keys if k in data},
        )
        with (Path(root) / "requests.jsonl").open("a", encoding="utf8") as f:
            print(json.dumps(record, ensure_ascii=False), file=f)
    return data

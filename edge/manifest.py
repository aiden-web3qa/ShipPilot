from datetime import datetime
from uuid import UUID

import rfc8785

from core.common import require, validate


def canonical(m):
    validate("Manifest", m)
    seen = {}
    last = 0
    require(m["manifest_version"] == 1 and m["local_ticket_id"].strip(), 422, "BAD_MANIFEST")
    if m["scan_value"] is None:
        require(m["purpose"] == "RETURN" and m["unreadable_reason"].strip(), 422, "UNREADABLE_REASON")
    else:
        require(m["scan_value"].strip(), 422, "EMPTY_SCAN")
    for a in m["assets"]:
        ident = str(UUID(a["asset_id"]))
        require(
            ident == a["asset_id"]
            and ident not in seen
            and last < a["seq"] <= 2147483647
            and a["bytes"] <= 5 * 1024**4,
            422,
            "ASSET_ORDER",
        )
        ref = a["source_asset_id"]
        require(ref is None or ref in seen, 422, "SOURCE_ASSET")
        require(
            datetime.fromisoformat(a["captured_at"]) >= datetime.fromisoformat(m["recorded_at"]),
            422,
            "CAPTURE_TIME",
        )
        if a["role"] == "VIDEO":
            require(a["view"] and a["clock"]["camera_id"] == a["view"], 422, "VIEW_CLOCK")
        seen[ident] = a
        last = a["seq"]
    return rfc8785.dumps(m)


def mapping(d):
    candidates = d.get("lookup", {}).get("candidates", [])
    hit = candidates[0] if len(candidates) == 1 and not d["lookup"]["truncated"] else {}
    return dict(
        order_id=hit.get("order_id"),
        package_id=hit.get("package_id"),
        return_id=hit.get("return_id"),
        mapping_version=1 if hit else None,
        parent_evidence_id=None,
    )

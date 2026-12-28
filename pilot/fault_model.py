"""Local component isolation. Replayable history doubles as the report consistency check."""

from datetime import datetime, timedelta
from uuid import uuid4

from core.common import digest, require, utc

VERSION = "fault/1"
COMPONENTS = ("queue", "model", "graph", "stamp")
SCOPE = ["DEMO", "SHOP-A", "WH1"]
FIELDS = {
    "isolate": {"components", "reason"},
    "probe": {"components", "reason"},
    "cancel": {"id", "reason"},
    "recover": {"id", "reason"},
    "report": set(),
}


def initial():
    return dict(revision=0, isolated=[], alerts=[], pending=None, last=None, events=[])


def components(items):
    require(
        isinstance(items, list)
        and 1 <= len(items) <= len(COMPONENTS)
        and all(isinstance(k, str) and k in COMPONENTS for k in items)
        and len(set(items)) == len(items),
        422,
        "FIELDS",
    )
    return [k for k in COMPONENTS if k in items]


def validate_input(data):
    op = data.get("action")
    require(
        isinstance(op, str)
        and op in FIELDS
        and set(data) == FIELDS[op] | {"revision", "action"}
        and type(data["revision"]) is int
        and data["revision"] >= 0
        and ("id" not in data or isinstance(data["id"], str) and 0 < len(data["id"]) <= 64),
        422,
        "FIELDS",
    )
    if "components" in data:
        components(data["components"])
    return op


def apply(board, e):
    op, ts, actor = e["action"], e["at"], e["actor"]
    items = components(e["components"])
    checks = e["checks"]
    pending = board["pending"]
    targets = set(items)
    current = set(board["isolated"])
    ticket = e["id"]
    require(
        e["revision"] == board["revision"] + 1
        and e["previous"] == (digest(board["events"][-1]) if board["events"] else "")
        and items == e["components"]
        and actor
        and e["reason"],
        409,
        "FAULT_STATE",
    )
    if op in ("isolate", "detect"):
        require(not targets.intersection(current) and not ticket, 409, "FAULT_SCOPE")
        board["alerts"].extend(
            dict(component=k, actor=actor, at=ts, reason=e["reason"], automatic=op == "detect")
            for k in items
        )
        current.update(targets)
        board["pending"] = None
        board["last"] = None
    else:
        require(targets <= current, 409, "FAULT_SCOPE")
        if pending:
            require(ticket == pending["id"] and items == pending["components"], 409, "FAULT_STALE")
        if op == "probe":
            require(not pending and ticket, 409, "FAULT_PENDING")
            board["pending"] = dict(
                id=ticket,
                components=items,
                actor=actor,
                at=ts,
                expires=utc(datetime.fromisoformat(ts) + timedelta(minutes=10)),
                reason=e["reason"],
            )
        elif op == "failed":
            require(bool(ticket) == bool(pending), 409, "FAULT_STATE")
            board["pending"] = None
        else:
            require(pending, 409, "FAULT_PENDING")
            if op == "recover":
                require(actor != pending["actor"], 403, "FAULT_ACTOR")
                require(pending["at"] <= ts < pending["expires"], 409, "FAULT_EXPIRED")
                current.difference_update(targets)
                board["alerts"] = [a for a in board["alerts"] if a["component"] not in targets]
            else:
                require(op in ("cancel", "expired", "restart"), 409, "FAULT_STATE")
                board["last"] = None
            board["pending"] = None
    if op in ("probe", "failed", "recover"):
        require(
            isinstance(checks, dict)
            and set(checks) == targets
            and all(type(x) is bool for x in checks.values())
            and all(checks.values()) == (op != "failed"),
            409,
            "FAULT_PROBE",
        )
        board["last"] = dict(components=items, at=ts, checks=checks, ok=op != "failed")
    else:
        require(checks == {}, 409, "FAULT_STATE")
    board["isolated"] = [k for k in COMPONENTS if k in current]
    board["revision"] = e["revision"]
    board["events"].append(e)


def record(board, op, actor, reason, when, items, checks=None):
    request = board["pending"] or {}
    ticket = uuid4().hex if op == "probe" else "" if op in ("isolate", "detect") else request.get("id", "")
    apply(
        board,
        dict(
            action=op,
            actor=actor,
            reason=reason,
            at=utc(when),
            components=components(items),
            checks=checks or {},
            revision=board["revision"] + 1,
            id=ticket,
            previous=digest(board["events"][-1]) if board["events"] else "",
        ),
    )


def validate_report(doc):
    require(
        doc["format"] == VERSION
        and doc["scope"] == SCOPE
        and doc["simulated"] is True
        and doc["field_signed"] is doc["production_open"] is False
        and type(doc["revision"]) is int
        and isinstance(doc["events"], list)
        and doc["events"],
        409,
        "FAULT_STATE",
    )
    board = initial()
    for e in doc["events"]:
        apply(board, e)
    require(all(doc[key] == value for key, value in board.items()), 409, "FAULT_STATE")
    require(doc["head"] == (digest(board["events"][-1]) if board["events"] else ""), 409, "FAULT_STATE")

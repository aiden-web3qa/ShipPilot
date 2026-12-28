"""Shift scheduling, capacity and separation of duties for local H08 trials."""

import re
from datetime import datetime, timedelta
from uuid import uuid4

from core.common import Problem, digest, require, utc
from pilot.identity_policy import STATIONS

VERSION = "trial/1"
CLOSED = frozenset(("CLOSED", "CANCELLED", "REJECTED"))
LIVE = frozenset(("APPROVED", "ACTIVE", "HANDOVER", "PAUSED"))
PARAMS = set("station orders limit start end primary backup reviewers minutes reserve".split())
ACTIONS = frozenset(
    "create cancel approve reject checkin pause resume handover withdraw takeover close report".split()
)


def window(value):
    try:
        if isinstance(value, str) and 10 < len(value) <= 40 and "T" in value:
            dt = datetime.fromisoformat(value)
            if dt.tzinfo:
                return utc(dt)
    except (ValueError, OverflowError):
        pass
    raise Problem(422, "TRIAL_WINDOW")


def team(batch):
    return {batch["primary"], batch["backup"], *batch["reviewers"]}


def people(env):
    return {
        r["username"]: r
        for r in env.accounts.directory()
        if r["enabled"]
        and not r["must_change"]
        and not r["locked_until"]
        and set(r["permissions"]).intersection(
            ("manage", "approve", "service", "risk", "shipping", "returns")
        )
    }


def validate_team(b, roster, *, signing=False):
    roles = {
        b["primary"]: {STATIONS[b["station"]]},
        b["backup"]: {STATIONS[b["station"]]},
        **{name: {"service", "risk"} for name in b["reviewers"]},
        b["actor"]: {"manage"},
    }
    if b["reviewer"]:
        roles[b["reviewer"]] = {"approve"}
    # An absent primary cannot hold up a pre-approved replacement.
    if b["operator"] == b["backup"]:
        roles.pop(b["primary"])
    for name, required in roles.items():
        r = roster.get(name)
        require(
            r
            and required.intersection(r["permissions"])
            and (not r["expires_at"] or r["expires_at"] >= b["end"]),
            409,
            "TRIAL_PEOPLE",
        )
        require(signing or r["revision"] == b["revisions"].get(name), 409, "TRIAL_CHANGED")


def schedule(b, batches):
    for other in batches:
        if other["id"] == b["id"] or other["status"] in CLOSED:
            continue
        if b["start"] < other["end"] and b["end"] > other["start"]:
            require(
                b["station"] != other["station"] and not team(b).intersection(team(other)),
                409,
                "TRIAL_CONFLICT",
            )


def draft(data, user, roster, stamp, generation):
    who = user["username"]
    require("manage" in user["permissions"], 403, "TRIAL_ACTOR")
    for k in ("station", "primary", "backup"):
        require(isinstance(data[k], str), 422, "TRIAL_FIELD")
    require(data["station"] in STATIONS, 422, "TRIAL_FIELD")
    for k, maximum in (("reviewers", 10), ("orders", 100)):
        items = data[k]
        require(
            isinstance(items, list)
            and 1 <= len(items) <= maximum
            and all(
                isinstance(v, str) and 1 <= len(v) <= 128 and v.isprintable() and v.strip() == v
                for v in items
            )
            and len(set(items)) == len(items),
            422,
            "TRIAL_FIELD",
        )
    for k, low, high in (("limit", 1, len(data["orders"])), ("minutes", 1, 120), ("reserve", 0, 80)):
        require(type(data[k]) is int and low <= data[k] <= high, 422, "TRIAL_FIELD")
    require(len(team(data)) == len(data["reviewers"]) + 2 and who not in team(data), 422, "TRIAL_PEOPLE")
    start, end = window(data["start"]), window(data["end"])
    duration = datetime.fromisoformat(end) - datetime.fromisoformat(start)
    require(
        utc(stamp - timedelta(minutes=15)) <= start <= utc(stamp + timedelta(days=7))
        and timedelta(minutes=15) <= duration <= timedelta(hours=12)
        and end > utc(stamp),
        422,
        "TRIAL_WINDOW",
    )
    row = {k: data[k] for k in PARAMS}
    row.update(
        id=uuid4().hex,
        actor=who,
        reviewer="",
        operator="",
        reason=data["reason"],
        approval="",
        start=start,
        end=end,
        paused_by="",
        status="PENDING",
        generation=generation,
        created=utc(stamp),
        approved="",
        closed="",
        revisions={},
        before_pause="",
    )
    validate_team(row, roster, signing=True)
    row["revisions"] = {k: roster[k]["revision"] for k in team(row) | {who}}
    return row


def capacity(b, stamp, used, pending):
    left = datetime.fromisoformat(b["end"]) - max(stamp, datetime.fromisoformat(b["start"]))
    seconds = max(0, left.days * 86400 + left.seconds)
    slots = seconds * len(b["reviewers"]) * (100 - b["reserve"]) // (6000 * b["minutes"])
    remaining = max(0, b["limit"] - used)
    return dict(remaining=remaining, used=used, capacity=slots, required=pending + remaining)


def actions(b, user):
    who = user["username"]
    rights = user["permissions"]
    manager = "manage" in rights
    independent = "approve" in rights and who != b["actor"] and who not in team(b)
    state = b["status"]
    result = []
    if manager or "approve" in rights:
        result.append("report")
    if state == "PENDING":
        if manager:
            result.append("cancel")
        if independent:
            result.extend(["approve", "reject"])
    if state in LIVE:
        if manager:
            result.append("close")
            if state != "PAUSED":
                result.append("pause")
            if state in ("ACTIVE", "APPROVED") and b["operator"] != b["backup"]:
                result.append("handover")
            if state == "HANDOVER":
                result.append("withdraw")
        if state == "PAUSED" and "approve" in rights and who not in team(b) and who != b["paused_by"]:
            result.append("resume")
        if state == "APPROVED" and who == (b["operator"] or b["primary"]):
            result.append("checkin")
        if state == "HANDOVER" and who == b["backup"]:
            result.append("takeover")
    return result


def record(board, b, op, actor, reason, stamp):
    board["revision"] += 1
    history = board["events"]
    event = dict(
        action=op,
        id=b["id"],
        actor=actor,
        reason=reason,
        at=utc(stamp),
        revision=board["revision"],
        status=b["status"],
        previous=b.get("head", ""),
        state=digest({k: v for k, v in b.items() if k != "head"}),
    )
    history.append(event)
    b["head"] = digest(event)


def validate_report(doc):
    b = doc["batch"]
    require(
        doc["format"] == VERSION
        and doc["simulated"] is True
        and doc["production_open"] is False
        and doc["field_signed"] is False
        and doc["scope"] == ["DEMO", "SHOP-A", "WH1"]
        and b["station"] in STATIONS
        and b["status"] in LIVE | CLOSED | {"PENDING"}
        and b["actor"] != b["reviewer"]
        and len(team(b)) == 2 + len(b["reviewers"])
        and not {b["actor"], b["reviewer"]}.intersection(team(b))
        and 0 <= b["used"] <= b["limit"] <= b["order_count"] <= 100
        and b["remaining"] == b["limit"] - b["used"]
        and b["start"] < b["end"]
        and "orders" not in b
        and re.fullmatch("[0-9a-f]{64}", b["orders_sha256"])
        and b["operator"] in ("", b["primary"], b["backup"]),
        409,
        "TRIAL_STATE",
    )
    if b["status"] in LIVE | {"CLOSED"}:
        require(b["reviewer"] and b["approved"] and b["approval"], 409, "TRIAL_STATE")
    head = ""
    rev = 0
    decisions = []
    for e in doc["events"]:
        require(
            e["id"] == b["id"]
            and e["previous"] == head
            and rev < e["revision"] <= doc["revision"]
            and e["action"] in (ACTIONS - {"report"}) | {"restart", "invalidate"}
            and re.fullmatch("[0-9a-f]{64}", e["state"])
            and (e["action"] == "create") == (rev == 0),
            409,
            "TRIAL_CHANGED",
        )
        if e["action"] in ("approve", "reject"):
            decisions.append((e["action"], e["actor"], e["reason"], e["at"]))
        head = digest(e)
        rev = e["revision"]
    require(
        doc["events"]
        and doc["events"][0]["actor"] == b["actor"]
        and doc["events"][0]["at"] == b["created"]
        and doc["events"][0]["reason"] == b["reason"]
        and decisions
        == (
            [("approve", b["reviewer"], b["approval"], b["approved"])]
            if b["approved"]
            else [("reject", b["reviewer"], b["approval"], b["closed"])]
            if b["status"] == "REJECTED"
            else []
        )
        and doc["events"][-1]["status"] == b["status"]
        and b["head"] == head,
        409,
        "TRIAL_CHANGED",
    )

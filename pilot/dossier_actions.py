"""Order-scoped collection, reconciliation and appeal controls."""

import hashlib
from uuid import uuid4

from psycopg.types.json import Jsonb

from core.common import digest, require
from pilot import dossier_pack as pack
from pilot import dossier_store as store
from pilot.chain_queue import COMMAND, Queue, enabled
from pilot.chain_queue import valid as matches
from pilot.dossier_book import (
    CONDITIONS,
    JOBS,
    RETURN,
    SHIP,
    basis,
    context,
    fact,
    inspect_case,
    leg,
    relevant,
)
from pilot.trade_write import advance, valid

RIGHTS = {
    "submit": {"service", "manage"},
    "judge": {"risk", "manage"},
    "request": {"service", "manage", "appeal"},
    "approve": {"approve"},
    "reject": {"approve"},
    "withdraw": {"approve"},
    "export": {"approve"},
}
OPTIONS = {
    "prepare": set(),
    "seal": set(),
    "release": {"note"},
    "submit": {"note", "image"},
    "judge": {"decision", "note", "confirmed"},
    "request": {"note"},
    "approve": {"note"},
    "reject": {"note"},
    "withdraw": {"note"},
    "export": set(),
}
COMMON = {"source", "oid", "cid", "action", "command_id", "revision", "version"}


def queue(repo):
    if not getattr(repo, "chain", None):
        repo.chain = Queue(repo)
    return repo.chain


def note(text):
    valid(isinstance(text, str) and text.isprintable() and 4 <= len(text.strip()) <= 240)
    return text.strip()


def prepared(c, repo, scope, order, events, case, op, b, who, items):
    from pilot import unified_hub
    from pilot.chain_work import weights

    cid = b["cid"]
    station = RETURN if cid else SHIP
    require(enabled(repo, station), 409, "DOSSIER_HOLD")
    if cid:
        require(
            case["kind"] in ("RETURN", "RETURN_REFUND") and case["state"] != "CANCELLED",
            409,
            "DOSSIER_KIND",
        )
    active = leg(events, cid)
    if op == "prepare":
        require(not active or active["action"] == "release", 409, "DOSSIER_DUPLICATE")
        return dict(
            station=station,
            parcel=("RET-" if cid else "SHP-") + uuid4().hex[:20].upper(),
            basis=basis(order, cid),
        )
    require(active and active["action"] == "prepare", 409, "DOSSIER_NOT_READY")
    parcel = active["body"]["parcel"]
    q = queue(repo)
    found = unified_hub.list_records(q.home, station, parcel=parcel)
    if op == "release":
        rows = q.rows(station, parcel)
        require(not found and (not rows or rows[0]["state"] == "ARCHIVED"), 409, "DOSSIER_ACTIVE")
        return dict(station=station, parcel=parcel, note=note(b["note"]))
    require(active["body"]["basis"] == basis(order, cid), 409, "DOSSIER_CHANGED")
    require(len(found) == 1, 409, "DOSSIER_NOT_READY")
    rec = unified_hub.verify(q.home, found[0]["attempt"])
    chain = rec["chain"]
    require(
        rec["verified"]
        and rec["station"] == station
        and rec["parcel"] == parcel
        and chain["mode"] == "SIMULATED"
        and rec["received_at"] >= active["at"],
        409,
        "DOSSIER_SOURCE",
    )
    require(sum(e["bytes"] for e in rec["files"]) <= 36 * 1024 * 1024, 409, "DOSSIER_LIMIT")
    for item in rec["files"]:
        items[item["name"]] = unified_hub.read(q.home, rec["attempt"], item["name"])
    store.one(store.inventory(items) == rec["files"])
    body = dict(
        **chain,
        **rec["summary"],
        digest=rec["digest"],
        received_at=rec["received_at"],
        basis=active["body"]["basis"],
        files=rec["files"],
    )
    if cid:
        body["weights"] = weights(rec["weights"])
    # Keep historical values unchanged. For a new order, the signed count is the only source of intake.
    if scope[0] == "SIM":
        fields = dict(oid=int(scope[1]), revision=order["revision"])
        update = None
        if not cid and order["state"] == "WAIT":
            update = "dispatch"
        if cid and case["state"] == "OPEN":
            update = "receive"
            w = body["weights"]
            fields.update(
                cid=int(cid),
                gross=body["gross_g"],
                wrap=w["packaging_g"] + w["ice_g"],
                other=w["other_g"],
                condition=CONDITIONS[body["condition"]],
            )
        if update:
            result = advance(c, update, fields)
            c.execute(
                """insert into ship_trade.trade_event(command,actor,digest,action,oid,cid,result)
                values(%s,%s,%s,%s,%s,%s,%s)""",
                (b["command_id"], who, digest(b), update, result["oid"], result["cid"], Jsonb(result)),
            )
            body["applied"] = update
    return body


def case_action(c, repo, scope, order, events, case, b, who, items):
    cid, op = b["cid"], b["action"]
    info = inspect_case(order, case, events)
    stage = info["stage"]
    body = dict(facts=info["facts"])
    if op != "export":
        body["note"] = note(b["note"])
    if op == "submit":
        valid(isinstance(b["image"], str))
        if b["image"]:
            raw, original_hash = pack.picture(b["image"])
            items["supplement.png"] = raw
            body["input_sha256"] = original_hash
        body["files"] = store.inventory(items)
        size = sum(
            f["bytes"] for e in relevant(events, cid) if e["action"] == "submit" for f in e["body"]["files"]
        )
        require(size + sum(map(len, items.values())) <= 16 * 1024 * 1024, 409, "DOSSIER_LIMIT")
        return body
    if op == "judge":
        decision = b["decision"]
        valid(isinstance(decision, str) and decision in pack.DECISIONS and type(b["confirmed"]) is bool)
        if decision != "MORE":
            require(not info["missing"] and stage != "MORE", 409, "DOSSIER_INCOMPLETE")
            require(not info["warnings"] or b["confirmed"], 409, "DOSSIER_DIFFERENCE")
            if scope[0] == "SIM" and case["state"] != "REVIEWED":
                result = advance(
                    c, "review", dict(oid=int(scope[1]), revision=order["revision"], cid=int(cid))
                )
                c.execute(
                    """insert into ship_trade.trade_event(command,actor,digest,action,oid,cid,result)
                    values(%s,%s,%s,'review',%s,%s,%s)""",
                    (b["command_id"], who, digest(b), result["oid"], result["cid"], Jsonb(result)),
                )
                order, _ = context(c, scope)
                case = next(v for v in order["cases"] if str(v["id"]) == cid)
                body["facts"] = digest(fact(order, case))
        require(stage not in ("REQUESTED", "APPROVED"), 409, "DOSSIER_STAGE")
        body.update(decision=decision, warnings=info["warnings"], confirmed=b["confirmed"])
    elif op == "request":
        require(stage == "JUDGED", 409, "DOSSIER_STAGE")
    elif op in ("approve", "reject"):
        require(stage == "REQUESTED", 409, "DOSSIER_STAGE")
        require(who != info["last"]["actor"], 403, "SAME_OPERATOR")
    elif op == "withdraw":
        require(stage == "APPROVED", 409, "DOSSIER_STAGE")
    else:
        require(op == "export" and stage == "APPROVED", 409, "DOSSIER_STAGE")
        # An existing package can be read again without another copy or another approval.
        require(
            not any(
                e["action"] == "export" and e["cid"] == cid and e["version"] > info["last"]["version"]
                for e in events
            ),
            409,
            "DOSSIER_DUPLICATE",
        )
        raw, pin = pack.render(c, repo.env, scope, order, case, events)
        items["dossier.zip"] = raw
        body.update(
            sha256=hashlib.sha256(raw).hexdigest(),
            pin=pin,
            files=store.inventory(items),
            approval=info["last"]["checksum"],
        )
    if op in ("approve", "judge", "request"):
        for e in relevant(events, cid):
            if e["action"] in ("seal", "submit"):
                store.checked_files(c, e)
    return body


def command(c, repo, user, b, cmd):
    who = user["username"]
    rights = set(user["permissions"])
    op, cid = b.get("action"), b.get("cid")
    valid(isinstance(op, str) and op in OPTIONS and set(b) == COMMON | OPTIONS[op])
    valid(isinstance(cid, str) and len(cid) <= 128 and (not cid or cid.isprintable()))
    valid(matches(COMMAND, cmd) and cmd == b["command_id"])
    valid(type(b["version"]) is int and type(b["revision"]) is int)
    need = ({"returns"} if cid else {"shipping"}) if op in JOBS else RIGHTS[op]
    require(
        rights & need and (op not in ("approve", "reject", "withdraw", "export") or "manage" in rights),
        403,
        "DOSSIER_DENIED",
    )
    require(
        enabled(repo, RETURN if cid else SHIP)
        and "exports" not in repo.data.get("switching", {}).get("paused", ()),
        409,
        "DOSSIER_HOLD",
    )
    scope = (b["source"], b["oid"])
    c.execute("select pg_advisory_xact_lock(580223,130)")
    fingerprint = digest(b)
    if not store.exists(c):
        store.create(c)
    other = c.execute(
        """select actor,request_hash,version from ship_dossier.dossier_event
                        where command=%s""",
        (cmd,),
    ).fetchone()
    if other:
        require(other[:2] == (who, fingerprint), 409, "DOSSIER_CONFLICT")
        return dict(version=other[2], replayed=True)
    order, events = context(c, scope)
    require(order.get("writable", True), 409, "DOSSIER_HOLD")
    require(order["revision"] == b["revision"] and len(events) == b["version"], 409, "DOSSIER_CHANGED")
    case = next((case for case in order["cases"] if str(case["id"]) == cid), None)
    require(case or (not cid and op in JOBS), 404, "ORDER_CASE_MISSING")
    items = {}
    if op in JOBS:
        body = prepared(c, repo, scope, order, events, case, op, b, who, items)
    else:
        body = case_action(c, repo, scope, order, events, case, b, who, items)
    entry = store.append(c, scope, events, cmd, fingerprint, who, op, cid, body, items)
    repo.change()
    return dict(version=entry["version"], replayed=False)

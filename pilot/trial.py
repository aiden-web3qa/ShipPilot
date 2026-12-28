"""Authenticated H08 shifts. Gateway and startup own the installation write barrier."""

from copy import deepcopy

from core.common import Problem, digest, now, require, utc
from pilot import continuity, switch_policy
from pilot import trial_lane as lane
from pilot import trial_model as model
from pilot.identity_policy import STATIONS
from pilot.persist_service import validate_reason
from pilot.verify_report import sign


def _board(repo):
    return repo.data.get("trials", dict(revision=0, controlled=[], batches=[], events=[]))


def _commit(repo, board):
    original = repo.data.get("trials")
    repo.data["trials"] = board
    try:
        repo.save()
    except Exception:
        if original is None:
            repo.data.pop("trials")
        else:
            repo.data["trials"] = original
        raise


def install(repo):
    lane.install(repo.env, lambda station, actor: admission(repo, station, actor))
    if not repo.data.get("trials"):
        return
    board = deepcopy(_board(repo))
    stamp = now()
    for b in board["batches"]:
        if b["status"] in model.CLOSED:
            continue
        # Never authorize a restored snapshot with the previous generation's roster.
        if b["generation"] != repo.data["active"]:
            b.update(status="CANCELLED", closed=utc(stamp), operator="", signed_in="")
            b["final"] = dict(
                used=0,
                remaining=b["limit"],
                capacity=0,
                required=b["limit"],
                metrics=_empty(),
                busy=False,
                blockers=["TRIAL_CHANGED"],
                unavailable=True,
            )
            model.record(
                board, b, "invalidate", "system", "业务库已更换，原排班失效，历史占额须查原库", stamp
            )
        elif b["signed_in"]:
            # A handover can be withdrawn, including after a pause. Never
            # let that indirect path reactivate a pre-restart sign-in.
            for field in ("status", "before_hand", "before_pause"):
                if b.get(field) == "ACTIVE":
                    b[field] = "APPROVED"
            b["signed_in"] = ""
            model.record(board, b, "restart", "system", "重启后需本人重新签到", stamp)
    if board["revision"] != repo.data["trials"]["revision"]:
        _commit(repo, board)


def _empty():
    return dict.fromkeys(["arrived", "completed", "pending", "oldest_minutes", "due_soon", "overdue"], 0)


def _protected(repo, station):
    switch = repo.data.get("switching", {})
    return (
        repo.data.get("protection")
        or (repo.data["pending"] and repo.data["pending"]["expires"] > utc(now()))
        or switch_policy.isolated(switch)
        or switch_policy.draining(switch)
        or {"service", station}.intersection(switch.get("paused", ()))
        or getattr(repo.env, "paused", False)
    )


def _measure(repo, b, roster, stamp, *, running=False):
    if b.get("final"):
        return b["final"]
    station = b["station"]
    stats = lane.metrics(repo.env, b)
    used = lane.usage(repo.env, b)
    require(0 <= used <= b["limit"], 409, "TRIAL_CHANGED")
    data = model.capacity(b, stamp, used, stats["pending"])
    blocked = []
    if _protected(repo, station):
        blocked.append("TRIAL_PROTECTED")
    if b["end"] <= utc(stamp):
        blocked.append("TRIAL_WINDOW")
    if b["generation"] != repo.data["active"]:
        blocked.append("TRIAL_CHANGED")
    try:
        model.validate_team(b, roster)
    except Problem as exc:
        blocked.append(exc.code)
    if not data["remaining"]:
        blocked.append("TRIAL_LIMIT")
    if data["capacity"] < data["required"]:
        blocked.append("TRIAL_CAPACITY")
    return dict(
        data, metrics=stats, busy=False if running else lane.busy(repo.env, station), blockers=blocked
    )


def _select(board, station, when):
    rows = [
        b
        for b in board["batches"]
        if b["station"] == station and b["status"] in model.LIVE and b["start"] <= when < b["end"]
    ]
    require(len(rows) <= 1, 409, "TRIAL_CONFLICT")
    return rows[0] if rows else None


def _access(row, actor, measure):
    require(row, 409, "TRIAL_WINDOW")
    require(row["status"] != "PAUSED", 409, "TRIAL_PAUSED")
    require(row["status"] == "ACTIVE", 409, "TRIAL_SHIFT")
    require(actor == row["operator"] and row.get("signed_in"), 403, "TRIAL_ACTOR")
    reasons = measure(row)["blockers"]
    if reasons:
        raise Problem(409, reasons[0])


def admission(repo, station, actor):
    """Invoked before issuing a permit and inside the edge writer for new scans."""
    board = _board(repo)
    if station not in board["controlled"]:
        return None
    stamp = now()
    row = _select(board, station, utc(stamp))
    _access(row, actor, lambda b: _measure(repo, b, model.people(repo.env), stamp, running=True))
    return row


def _visible(b, data, stamp, user, full):
    row = {k: v for k, v in b.items() if k not in ("final", "revisions", "generation", "before_pause")}
    row.update(
        data,
        order_count=len(b["orders"]),
        expired=b["end"] <= utc(stamp),
        early=b["start"] > utc(stamp),
        actions=model.actions(b, user),
    )
    if not full:
        row.update(orders=[], reviewers=[], reason="", approval="", actor="", reviewer="", paused_by="")
    return row


def state(repo, user):
    board = _board(repo)
    rights = set(user["permissions"])
    stamp = now()
    full = bool(rights.intersection({"manage", "approve"}))
    roster = model.people(repo.env) if full or board["controlled"] else {}
    cache = {}

    def measure(b):
        if b["id"] not in cache:
            cache[b["id"]] = _measure(repo, b, roster, stamp)
        return cache[b["id"]]

    batches = [
        _visible(b, measure(b), stamp, user, full)
        for b in board["batches"]
        if full or (STATIONS[b["station"]] in rights and user["username"] in (b["primary"], b["backup"]))
    ]
    lanes = {}
    for station, role in STATIONS.items():
        if not full and role not in rights:
            continue
        controlled = station in board["controlled"]
        row = _select(board, station, utc(stamp))
        code = ""
        if controlled:
            try:
                _access(row, user["username"], measure)
            except Problem as exc:
                code = exc.code
        lanes[station] = dict(
            controlled=controlled,
            allowed=not code,
            code=code,
            remaining=measure(row)["remaining"]
            if row and (full or user["username"] in (row["primary"], row["backup"]))
            else 0,
        )
    return dict(
        simulated=True,
        production_open=False,
        field_signed=False,
        revision=board["revision"],
        now=utc(stamp),
        fingerprint=continuity.pin(repo.env),
        controlled=[s for s in board["controlled"] if s in lanes],
        lanes=lanes,
        batches=batches,
        events=list(reversed(board["events"][-100:])) if full else [],
        orders=lane.catalog(repo.env) if full else [],
        people=[
            {k: r[k] for k in ("username", "display", "permissions")}
            for r in roster.values()
            if not r["expires_at"] or r["expires_at"] > utc(stamp)
        ]
        if full
        else [],
    )


def _report(repo, board, b, stamp, user):
    require(continuity.pin(repo.env) == repo.data.get("anchor_pin"), 409, "UNTRUSTED_KEY")
    row = _visible(b, _measure(repo, b, model.people(repo.env), stamp), stamp, user, True)
    row["orders_sha256"] = digest(sorted(row.pop("orders")))
    row.pop("actions")
    events = [e for e in board["events"] if e["id"] == b["id"]]
    doc = dict(
        format=model.VERSION,
        at=utc(stamp),
        scope=["DEMO", "SHOP-A", "WH1"],
        simulated=True,
        production_open=False,
        field_signed=False,
        batch=row,
        events=events,
        revision=board["revision"],
    )
    model.validate_report(doc)
    return sign(repo.env.anchor_sign, doc)


def _transition(repo, board, b, user, op, reason, stamp):
    actor = user["username"]
    iso = utc(stamp)
    prev = b["status"]
    if op in ("reject", "cancel", "close"):
        data = _measure(repo, b, model.people(repo.env), stamp)
        require(op != "close" or not data["busy"], 409, "TRIAL_BUSY")
        if op == "reject":
            b.update(reviewer=actor, approval=reason)
        b.update(
            closed=iso,
            final=data,
            status={"reject": "REJECTED", "cancel": "CANCELLED", "close": "CLOSED"}[op],
        )
    elif op == "pause":
        b.update(status="PAUSED", paused_by=actor, before_pause=prev)
    elif op == "handover":
        require(b["start"] <= iso < b["end"], 409, "TRIAL_WINDOW")
        require(not lane.busy(repo.env, b["station"]), 409, "TRIAL_BUSY")
        b.update(status="HANDOVER", before_pause=prev)
        b["before_hand"] = prev
    else:
        if op == "approve":
            model.schedule(b, board["batches"])
            b.update(status="APPROVED", reviewer=actor, approved=iso, approval=reason)
            b["revisions"][actor] = user["revision"]
            if b["station"] not in board["controlled"]:
                board["controlled"].append(b["station"])
        elif op == "resume":
            b.update(status=b["before_pause"], paused_by="", before_pause="")
        elif op == "withdraw":
            b.update(status=b["before_hand"])
        elif op in ("checkin", "takeover"):
            b.update(operator=actor, signed_in=iso, status="ACTIVE")
        else:
            raise Problem(409, "TRIAL_STATE")
        if b["status"] in ("ACTIVE", "HANDOVER"):
            require(b["start"] <= iso < b["end"], 409, "TRIAL_WINDOW")
        lane.check_orders(repo.env, b)
        data = _measure(repo, b, model.people(repo.env), stamp)
        if data["blockers"]:
            raise Problem(409, data["blockers"][0])
        require(
            not data["busy"]
            or (op == "approve" and iso < b["start"] and _select(board, b["station"], iso)),
            409,
            "TRIAL_BUSY",
        )
        if op == "approve":
            b["at_approval"] = data
    model.record(board, b, op, actor, reason, stamp)


def handle(repo, req, user, data):
    rights = set(user["permissions"])
    require(rights.intersection(("shipping", "returns", "manage", "approve")), 403, "TRIAL_ACTOR")
    require(not req.query_params, 422, "TRIAL_FIELD")
    if req.method == "GET" and req.url.path == "/trial/state":
        return state(repo, user)
    require(req.method == "POST" and req.url.path == "/trial/actions", 422, "TRIAL_FIELD")
    op = data.get("action")
    require(isinstance(op, str) and op in model.ACTIONS, 422, "TRIAL_FIELD")
    fields = {"action", "revision"} | (model.PARAMS if op == "create" else {"id"})
    if op != "report":
        fields.add("reason")
    require(set(data) == fields and type(data["revision"]) is int, 422, "TRIAL_FIELD")
    require(op == "create" or isinstance(data["id"], str), 422, "TRIAL_FIELD")
    board = deepcopy(_board(repo))
    require(data["revision"] == board["revision"], 409, "TRIAL_STALE")
    who = user["username"]
    stamp = now()
    if op != "report":
        reason = validate_reason(data["reason"])
    if op == "create":
        b = model.draft(dict(data, reason=reason), user, model.people(repo.env), stamp, repo.data["active"])
        b["signed_in"] = ""
        model.schedule(b, board["batches"])
        lane.check_orders(repo.env, b)
        board["batches"].insert(0, b)
        model.record(board, b, op, who, reason, stamp)
    else:
        b = next((r for r in board["batches"] if r["id"] == data["id"]), None)
        require(b and op in model.actions(b, user), 403, "TRIAL_ACTOR")
        if op == "report":
            return _report(repo, board, b, stamp, user)
        _transition(repo, board, b, user, op, reason, stamp)
    _commit(repo, board)
    return state(repo, user)

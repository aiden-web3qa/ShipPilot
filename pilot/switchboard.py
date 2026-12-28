"""H07 controlled local component rollout. Caller owns env.freeze for the entire operation."""

import base64
import time
from copy import deepcopy
from datetime import timedelta
from uuid import uuid4

from core.common import Problem, digest, now, require, utc
from pilot import continuity
from pilot import switch_flight as flight
from pilot import switch_runtime as runtime
from pilot.persist_check import crosscheck, idle
from pilot.switch_policy import SCOPES, TARGETS, draining, in_window, isolated
from pilot.verify_report import sign

VERSION = "switch/1"
FIELDS = {
    "pause": {"scope", "reason"},
    "resume": {"scope", "reason"},
    "plan": {"target", "fault", "reason"},
    "rollback": {"reason"},
    "apply": {"id", "reason"},
    "cancel": {"id", "reason"},
    "report": {"id"},
    "recover": {"reason"},
}


def initial():
    return dict(
        revision=0,
        active=runtime.defaults(),
        previous=None,
        paused=[],
        pending=None,
        last=None,
        events=[],
        journal=None,
        isolated=False,
        expected=None,
        checkpoint=None,
    )


def valid(versions):
    return (
        isinstance(versions, dict)
        and set(versions) == set(TARGETS)
        and all(x in ("v1", "v2") for x in versions.values())
    )


def _persist(repo, board, action, actor, reason, ident=""):
    old = repo.data.get("switching")
    board["revision"] += 1
    board["events"] = [
        dict(action=action, actor=actor, at=utc(now()), reason=reason, id=ident),
        *board["events"][:99],
    ]
    repo.data["switching"] = board
    try:
        repo.save()
    except Exception:
        repo.data["switching"] = old
        raise


def _check(repo, versions, probe=False):
    require(valid(versions), 409, "SWITCH_TARGET")
    result = (runtime.probe if probe else runtime.preflight)(repo.env, versions)
    require(result["ok"] and result["versions"] == versions, 409, "RUNTIME_FAILED")
    inputs = {
        x["target"]: x["sha256"]
        for x in result["components"]
        if x["ok"] and versions[x["target"]] == x["version"]
    }
    require(set(inputs) == set(TARGETS), 409, "RUNTIME_FAILED")
    return result, digest(inputs)


def _verify_current(repo, board, probe=False):
    result, actual = _check(repo, board["active"], probe)
    require(not board["expected"] or board["expected"] == actual, 409, "RUNTIME_FAILED")
    return result, actual


def _expire(repo):
    board = deepcopy(repo.data["switching"])
    p = board["pending"]
    if not p or draining(board):
        return False
    board["pending"] = None
    _persist(repo, board, "expired", "system", "SWITCH_EXPIRED", p["id"])
    return True


def _event_error(exc):
    return exc.code if isinstance(exc, Problem) else "CHECK_FAILED"


def _check_idle(repo):
    env = repo.env
    idle(env)
    require(not repo.pending(), 409, "PENDING_CHANGE")
    require(not repo.data.get("protection"), 409, "SWITCH_BLOCKED")
    require(continuity.pin(env) == repo.data.get("anchor_pin"), 409, "UNTRUSTED_KEY")


def _safe_rows(repo):
    _check_idle(repo)
    rows = flight.snapshot(repo.env)
    require(not rows["blockers"], 409, "SWITCH_BLOCKED")
    return rows


def _visible_plan(p):
    return (
        None
        if not p
        else {
            k: p[k]
            for k in (
                "id",
                "kind",
                "actor",
                "at",
                "expires_at",
                "reason",
                "target",
                "fault",
                "digest",
                "backup_id",
            )
        }
    )


def state(repo):
    board = repo.data["switching"]
    try:
        rows = flight.snapshot(repo.env)
    except Exception:
        rows = dict(stations=[], counts={}, blockers=["CHECK_FAILED"])
    blockers = list(rows["blockers"])
    if repo.data.get("protection"):
        blockers.append("INTEGRITY")
    if repo.pending():
        blockers.append("PENDING_CHANGE")
    if isolated(board):
        blockers.append("SWITCH_ISOLATED")
    try:
        result, _ = _verify_current(repo, board)
        free = result["free_bytes"] // 1048576
        health = [
            dict(component=x["target"], version=x["version"], ok=True, sha256=x["sha256"])
            for x in result["components"]
        ]
    except Exception as exc:
        blockers.append(_event_error(exc))
        free = 0
        health = [dict(component=t, version=v, ok=False, sha256="") for t, v in board["active"].items()]
    return dict(
        revision=board["revision"],
        simulated=True,
        production_open=False,
        field_signed=False,
        active=board["active"],
        previous=board["previous"],
        paused=board["paused"],
        fingerprint=continuity.pin(repo.env),
        pending=_visible_plan(board["pending"]),
        isolated=isolated(board),
        last=board["last"],
        events=board["events"],
        health=health,
        free_mb=free,
        stations=rows["stations"],
        counts=rows["counts"],
        blockers=sorted(set(blockers)),
    )


def _plan(repo, board, user, b, reason):
    require(not board["pending"], 409, "SWITCH_BUSY")
    rollback = b["action"] == "rollback"
    target = board["previous"] if rollback else b["target"]
    require(not rollback or target is not None, 409, "SWITCH_PREVIOUS")
    require(valid(target), 409, "SWITCH_TARGET")
    require(target != board["active"], 409, "SWITCH_NO_CHANGE")
    fault = b.get("fault", "none")
    require(
        fault == "none" or (fault in TARGETS and board["active"][fault] != target[fault]), 422, "FIELDS"
    )
    _safe_rows(repo)
    _, source = _verify_current(repo, board, True)
    _, destination = _check(repo, target)
    if rollback:
        require(destination == board["previous_digest"], 409, "SWITCH_CHANGED")
    # A checkpoint is evidence for the transition, never the rollback mechanism.
    checkpoint = repo.backup("manual", user["username"])
    continuity.load(repo, checkpoint)
    repo.verify(checkpoint)
    rows = _safe_rows(repo)
    issued = now()
    p = dict(
        id=uuid4().hex,
        kind="rollback" if rollback else "upgrade",
        actor=user["username"],
        actor_revision=user["revision"],
        at=utc(issued),
        expires_at=utc(issued + timedelta(minutes=30)),
        reason=reason,
        target=target,
        before=board["active"],
        fault=fault,
        digest=rows["digest"],
        backup_id=checkpoint["id"],
        generation=repo.data["active"],
        epoch=repo.data["epoch"],
        source=source,
        destination=destination,
    )
    board["pending"] = p
    _persist(repo, board, b["action"], user["username"], reason, p["id"])


def _before(repo, p, user):
    require(p["actor"] != user["username"], 403, "SAME_OPERATOR")
    require(
        p["generation"] == repo.data["active"]
        and p["epoch"] == repo.data["epoch"]
        and repo.admin_valid(dict(username=p["actor"], revision=p["actor_revision"])),
        409,
        "SWITCH_CHANGED",
    )
    rows = _safe_rows(repo)
    require(rows["digest"] == p["digest"], 409, "SWITCH_CHANGED")
    point = repo.get(p["backup_id"])
    repo.verify(point)
    continuity.load(repo, point)
    require(
        repo.eligible(point) and not continuity.compare_restored(repo, point, repo.env),
        409,
        "SWITCH_CHANGED",
    )
    _, src = _verify_current(repo, repo.data["switching"], True)
    _, dst = _check(repo, p["target"])
    require(src == p["source"] and dst == p["destination"], 409, "SWITCH_CHANGED")
    require(in_window(p, utc(now())), 409, "SWITCH_EXPIRED")
    require(
        repo.admin_valid(user)
        and repo.admin_valid(dict(username=p["actor"], revision=p["actor_revision"])),
        409,
        "SWITCH_CHANGED",
    )
    return rows


def _validate_after(repo, versions, expected, fault="none"):
    _, actual = _check(repo, versions, True)
    require(expected == actual, 409, "SWITCH_CHANGED")
    require(fault == "none", 409, "PROBE_FAILED")
    audit = crosscheck(repo.env)
    require(audit["anchored"] == audit["audit"], 409, "INTEGRITY")
    return _safe_rows(repo)


def _finish(repo, board, j, after, status, error, started, differences):
    p = j["plan"]
    report = dict(
        id=p["id"],
        kind=p["kind"],
        actor=p["actor"],
        reviewer=j["reviewer"],
        at=utc(now()),
        reason=p["reason"],
        approval=j["approval"],
        status=status,
        error=error,
        seconds=round(time.monotonic() - started, 3),
        before=p["before"],
        target=p["target"],
        after=board["active"],
        differences=len(differences),
        items=differences[:100],
        backup_id=p["backup_id"],
        trigger=j.get("trigger", "approval"),
        origin_id=j.get("origin_id", ""),
        at_request=p["at"],
        at_attempt=j["at"],
        fault=p["fault"],
        before_digest=p["digest"],
        after_digest=after["digest"] if after else "",
        counts=j["counts"],
        stations=j["stations"],
        paused=board["paused"],
        installation=repo.data["install"],
        generation=p["generation"],
        source=p["source"],
        destination=p["destination"],
    )
    board["last"] = report
    board["pending"] = None
    board["journal"] = None
    board["isolated"] = status == "ISOLATED"
    board["checkpoint"] = j if board["isolated"] else None
    if j.get("trigger") == "watchdog":
        board.update(previous=None, previous_digest=None, established=None)
    _persist(
        repo,
        board,
        status,
        "system" if j.get("trigger") == "watchdog" else j["reviewer"],
        error or j["approval"],
        p["id"],
    )


def _fallback(repo, board, j, error, started, differences):
    p = j["plan"]
    board["active"] = p["before"]
    board["expected"] = p["source"]
    # Install the known-good selection in memory while the persistent journal still blocks intake.
    repo.data["switching"]["active"] = p["before"]
    after = None
    try:
        after = _validate_after(repo, p["before"], p["source"])
        require(after["digest"] == p["digest"], 409, "SWITCH_CHANGED")
        status = "ROLLED_BACK"
    except Exception as exc:
        status = "ISOLATED"
        error = error + "/" + _event_error(exc)
    _finish(repo, board, j, after, status, error, started, differences)


def _apply(repo, board, user, reason):
    started = time.monotonic()
    p = board["pending"]
    before = _before(repo, p, user)
    j = dict(
        plan=p,
        reviewer=user["username"],
        reviewer_revision=user["revision"],
        approval=reason,
        at=utc(now()),
        counts=before["counts"],
        stations=before["stations"],
        records=before["rows"],
    )
    board.update(journal=j, pending=None)
    _persist(repo, board, "switching", user["username"], reason, p["id"])
    # Always commit the intent before installing a candidate. No other request is admitted here.
    board = deepcopy(board)
    differences = []
    try:
        board.update(active=p["target"], expected=p["destination"])
        _persist(repo, board, "activated", user["username"], reason, p["id"])
        after = _validate_after(repo, p["target"], p["destination"], p["fault"])
        differences = flight.compare(before, after)
        require(not differences and after["digest"] == before["digest"], 409, "SWITCH_CHANGED")
    except Exception as exc:
        _fallback(repo, deepcopy(repo.data["switching"]), j, _event_error(exc), started, differences)
    else:
        final = deepcopy(board)
        final.update(
            previous=p["before"],
            previous_digest=p["source"],
            established={k: v for k, v in j.items() if k != "records"},
        )
        _finish(repo, final, j, after, "APPLIED", "", started, [])


def monitor(repo):
    """Recheck active file signatures at admission and on the periodic timer.

    A later package failure is distinct from an unsuccessful approval. Only an
    already authorized pairing with an intact previous selection can fall back.
    """
    active = repo.data.get("switching")
    if not active or active["journal"] or (active["isolated"] and not active.get("retry")):
        return
    try:
        require(runtime.identity(active["active"]) == active["expected"], 409, "SWITCH_PACKAGE")
    except Exception as exc:
        error = _event_error(exc)
    else:
        return
    board = deepcopy(active)
    known = board.get("established")
    if not board["isolated"]:
        board.update(isolated=True, retry=bool(known), pending=None)
        _persist(repo, board, "isolate", "system", error)
        board = deepcopy(board)
    if not known:
        return
    start = time.monotonic()
    try:
        previous = board["previous"]
        require(
            previous == known["plan"]["before"] and board["active"] == known["plan"]["target"],
            409,
            "SWITCH_CHANGED",
        )
        _safe_rows(repo)
        _, src = _check(repo, previous, True)
        require(src == known["plan"]["source"], 409, "SWITCH_CHANGED")
        point = repo.backup("manual", "system")
        repo.verify(point)
        continuity.load(repo, point)
        before = _safe_rows(repo)
    except Exception:
        # A recording, live transfer or unhealthy standby keeps intake closed.
        return
    p = dict(
        known["plan"],
        id=uuid4().hex,
        backup_id=point["id"],
        digest=before["digest"],
        generation=repo.data["active"],
        epoch=repo.data["epoch"],
        fault="none",
    )
    j = dict(
        known,
        trigger="watchdog",
        origin_id=known["plan"]["id"],
        plan=p,
        at=utc(now()),
        counts=before["counts"],
        stations=before["stations"],
        records=before["rows"],
    )
    board.update(journal=j, retry=False)
    _persist(repo, board, "watchdog", "system", error, p["id"])
    _fallback(repo, deepcopy(board), j, error, start, [])


def _reviewed_state(repo, user, j, check):
    # Switching never replays the old queue. Only independently reviewed,
    # restrictive updates after isolation may explain a changed fingerprint.
    for point in repo.data["backups"]:
        doc = continuity.view(repo, point)
        if not doc or not doc["review"] or doc["review"]["actor"] != user["username"]:
            continue
        # An unused installation has no audit event to anchor. Keep the H06
        # report unanchored and require the original, empty snapshot verbatim.
        pristine = (
            doc["audit"] == 0
            and not any(doc["counts"].values())
            and not any(check["counts"].values())
            and j["plan"]["digest"] == check["digest"]
        )
        if (
            doc["stale"]
            or not doc["current"]
            or not doc["consistent"]
            or not (doc["anchored"] or pristine)
            or doc["differences"]
            or doc["replay"]["unresolved"]
            or point["at"] < j["at"]
            or doc["review"]["revision"] != user["revision"]
            or not repo.eligible(point)
            or not repo.admin_valid(dict(username=doc["actor"], revision=doc["actor_revision"]))
        ):
            continue
        repo.verify(point)
        require(not continuity.compare_restored(repo, point, repo.env), 409, "SWITCH_CHANGED")
        original = j["records"]
        for label in (
            "orders",
            "assets",
            "receipts",
            "receipt_keys",
            "signers",
            "local_command",
            "local_result",
            "trusted_receipt",
            "upload",
            "upload_part",
            "case_action",
            "assignment",
        ):
            require(check["rows"].get(label) == original.get(label), 409, "SWITCH_CHANGED")
        flight.review_jobs(repo.env, j, check)
        for label, entries in original.items():
            require(set(entries) <= set(check["rows"].get(label, {})), 409, "SWITCH_CHANGED")
        return doc["run_id"]
    return None


def restart(repo):
    board = deepcopy(repo.data.get("switching") or initial())
    repo.data["switching"] = deepcopy(board)
    if board["journal"]:
        _fallback(repo, board, board["journal"], "SWITCH_INTERRUPTED", time.monotonic(), [])
        return
    if board["pending"]:
        ident = board["pending"]["id"]
        board["pending"] = None
        _persist(repo, board, "cancel", "system", "RESTART", ident)
        board = deepcopy(board)
    if board["expected"]:
        monitor(repo)
        board = deepcopy(repo.data["switching"])
    try:
        _, identity = _verify_current(repo, board, True)
        board["expected"] = identity
    except Exception as exc:
        board["isolated"] = True
        _persist(repo, board, "isolate", "system", _event_error(exc))
    else:
        repo.data["switching"] = board


def _recover(repo, board, user, reason):
    require(board["isolated"] and not board["journal"], 409, "SWITCH_CHANGED")
    _check_idle(repo)
    _, actual = _verify_current(repo, board, True)
    check = _safe_rows(repo)
    crosscheck(repo.env)
    j = board["checkpoint"]
    if j:
        same_reviewer = j["reviewer"] == user["username"] and j.get("reviewer_revision") == user["revision"]
        if check["digest"] != j["plan"]["digest"] or not same_reviewer:
            review_id = _reviewed_state(repo, user, j, check)
            require(
                review_id,
                409 if same_reviewer else 403,
                "SWITCH_REVIEW" if same_reviewer else "ACCOUNT_DENIED",
            )
            reason = reason + " · " + review_id
    board.update(isolated=False, retry=False, checkpoint=None, expected=actual)
    _persist(repo, board, "recover", user["username"], reason)


def _report(repo, board, ident):
    last = board["last"]
    require(last and last["id"] == ident, 409, "SWITCH_REPORT")
    require(continuity.pin(repo.env) == repo.data.get("anchor_pin"), 409, "UNTRUSTED_KEY")
    packet = sign(
        repo.env.anchor_sign,
        dict(last, format=VERSION, simulated=True, production_open=False, field_signed=False),
    )
    for key in ("signature", "public_key"):
        packet[key + "_b64"] = base64.b64encode(bytes.fromhex(packet[key])).decode("ascii")
    return packet


def validate(packet):
    r = packet["report"]
    for field in ("public_key", "signature"):
        require(
            base64.b64decode(packet[field + "_b64"], validate=True) == bytes.fromhex(packet[field]),
            409,
            "SIGNATURE",
        )
    require(
        r["simulated"] is True
        and r["production_open"] is r["field_signed"] is False
        and r["actor"] != r["reviewer"]
        and r["kind"] in ("upgrade", "rollback")
        and all(valid(r[k]) for k in ("before", "target", "after"))
        and r["before"] != r["target"]
        and r["status"] in ("APPLIED", "ROLLED_BACK", "ISOLATED")
        and r["after"] == (r["target"] if r["status"] == "APPLIED" else r["before"])
        and (r["status"] == "ISOLATED" or r["before_digest"] == r["after_digest"])
        and (
            r["status"] != "APPLIED" or (not r["error"] and not r["differences"] and r["fault"] == "none")
        ),
        409,
        "SCOPE",
    )


def handle(repo, req, user, b):
    from pilot.persist_service import validate_reason

    require("accounts" in user["permissions"] and user["roles"] == ["ADMIN"], 403, "ACCOUNT_DENIED")
    require(not req.query_params, 422, "FIELDS")
    monitor(repo)
    expired = _expire(repo)
    if req.method == "GET" and req.url.path == "/switch/state":
        return state(repo)
    require(req.method == "POST" and req.url.path == "/switch/actions", 422, "FIELDS")
    op = b.get("action")
    require(
        isinstance(op, str)
        and op in FIELDS
        and set(b) == FIELDS[op] | {"action", "revision"}
        and type(b["revision"]) is int
        and ("id" not in b or isinstance(b["id"], str)),
        422,
        "FIELDS",
    )
    board = deepcopy(repo.data["switching"])
    require(not expired or op != "apply", 409, "SWITCH_EXPIRED")
    require(b["revision"] == board["revision"], 409, "SWITCH_STALE")
    if op == "report":
        return _report(repo, board, b["id"])
    reason = validate_reason(b["reason"])
    actor = user["username"]
    try:
        if op == "recover":
            _recover(repo, board, user, reason)
        else:
            require(not isolated(board), 409, "SWITCH_ISOLATED")
            if op in ("pause", "resume"):
                require(not board["pending"] and not repo.pending(), 409, "SWITCH_BUSY")
                scope = b["scope"]
                require(scope in SCOPES, 422, "FIELDS")
                paused = set(board["paused"])
                require((scope in paused) == (op == "resume"), 409, "SWITCH_NO_CHANGE")
                if op == "resume":
                    _verify_current(repo, board, True)
                    paused.remove(scope)
                else:
                    paused.add(scope)
                board["paused"] = sorted(paused)
                _persist(repo, board, op, actor, reason, scope)
            elif op in ("plan", "rollback"):
                _plan(repo, board, user, b, reason)
            else:
                p = board["pending"]
                require(p and p["id"] == b["id"], 409, "SWITCH_STALE")
                if op == "cancel":
                    board["pending"] = None
                    _persist(repo, board, op, actor, reason, p["id"])
                else:
                    _apply(repo, board, user, reason)
        return state(repo)
    except Problem as exc:
        repo.event("switch_failed", actor, reason=exc.code)
        raise
    except Exception as exc:
        repo.event("switch_failed", actor, reason=type(exc).__name__)
        raise Problem(409, "SWITCH_BLOCKED") from exc

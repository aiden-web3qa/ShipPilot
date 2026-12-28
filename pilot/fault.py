"""Manage local optional components under the installation's existing writer lock."""

from copy import deepcopy

from core.common import Problem, digest, now, require, utc
from pilot import continuity, fault_runtime, switch_policy
from pilot import fault_model as model
from pilot.persist_service import validate_reason
from pilot.verify_report import sign


def _board(repo):
    return repo.data.get("faults", model.initial())


def _commit(repo, board, *, emergency=False):
    previous = repo.data.get("faults")
    repo.data["faults"] = board
    try:
        repo.save()
    except Exception as exc:
        if emergency:
            # Fail closed in the running process even when the volume is full.
            repo.fault_dirty = True
            return
        if previous is None:
            repo.data.pop("faults")
        else:
            repo.data["faults"] = previous
        raise Problem(409, "FAULT_UNAVAILABLE") from exc
    repo.fault_dirty = False


def reconcile(repo):
    board = _board(repo)
    if getattr(repo, "fault_dirty", False):
        _commit(repo, board, emergency=True)
    try:
        if board["isolated"]:
            fault_runtime.isolate(repo.env, board["isolated"])
        repo.fault_incomplete = False
    except Exception:
        # The gate is durable before the conversion. Repeating it is idempotent.
        repo.fault_incomplete = True


def _stop(repo, board, items, actor, reason, *, automatic=False):
    model.record(board, "detect" if automatic else "isolate", actor, reason, now(), items)
    board.pop("binding", None)
    _commit(repo, board, emergency=True)
    reconcile(repo)


def signal(repo, component):
    # Called only outside the failing component's DB transaction, under env.freeze.
    board = _board(repo)
    if component not in board["isolated"]:
        _stop(repo, deepcopy(board), [component], "system", "运行检测异常，已自动隔离", automatic=True)


def install(repo):
    env = repo.env
    env.fault_signal = lambda component: signal(repo, component)
    fault_runtime.install(env)
    board = deepcopy(_board(repo))
    if pending := board["pending"]:
        model.record(board, "restart", "system", "重启后须重新探测", now(), pending["components"])
        board.pop("binding", None)
        _commit(repo, board)
    reconcile(repo)


def _metrics(env):
    try:
        with env.app.state.db.transaction("DEMO") as c:
            load = c.execute(
                """with open_items as (
                  select r.return_id, r.deadline_at, min(e.created_at) as arrived
                  from return_case r left join outbox e on r.tenant_id=e.tenant_id
                    and e.resource_id=r.return_id and e.event_type='RETURN_OPEN'
                    and e.scope->>'shop_id'='SHOP-A'
                  where r.tenant_id='DEMO' and r.shop_id='SHOP-A'
                    and r.status not in ('CLOSED','CANCELLED','DECIDED')
                  group by r.return_id,r.deadline_at)
                select count(*) waiting,
                count(*) filter(where deadline_at<=now()) overdue,
                count(*) filter(where deadline_at>now() and deadline_at<=now()+interval '1 hour') due_soon,
                greatest(0,floor(extract(epoch from (now()-min(arrived)))/60))::bigint oldest_minutes
                from open_items"""
            ).fetchone()
        return dict(available=True, **load, **fault_runtime.metrics(env))
    except Exception:
        return dict(
            available=False,
            waiting=0,
            overdue=0,
            due_soon=0,
            oldest_minutes=0,
            pending=0,
            manual=0,
            stamps=0,
        )


def _blocked(repo, metrics):
    sw = repo.data.get("switching", {})
    blockers = []
    if (
        repo.data.get("protection")
        or (repo.data.get("pending") and repo.data["pending"]["expires"] > utc(now()))
        or getattr(repo.env, "paused", False)
        or switch_policy.isolated(sw)
        or switch_policy.draining(sw)
        or "service" in sw.get("paused", [])
    ):
        blockers.append("FAULT_PROTECTED")
    if "assist" in sw.get("paused", []):
        blockers.append("FAULT_ASSIST")
    if (
        not metrics["available"]
        or getattr(repo, "fault_dirty", False)
        or getattr(repo, "fault_incomplete", False)
    ):
        blockers.append("FAULT_UNAVAILABLE")
    return blockers


def _stamp_blocker(repo):
    if "stamp" in _board(repo)["isolated"]:
        return "FAULT_ISOLATED"
    return next((b for b in _blocked(repo, dict(available=True)) if b != "FAULT_ASSIST"), None)


def require_stamp(repo):
    blocker = _stamp_blocker(repo)
    if blocker:
        require(False, 409, blocker)


def _expire(repo):
    board = deepcopy(_board(repo))
    pending = board["pending"]
    if not pending or pending["at"] <= utc(now()) < pending["expires"]:
        return False
    model.record(board, "expired", "system", "复核窗口已失效", now(), pending["components"])
    board.pop("binding", None)
    _commit(repo, board)
    return True


def state(repo):
    board = _board(repo)
    metrics = _metrics(repo.env)
    return dict(
        simulated=True,
        production_open=False,
        field_signed=False,
        revision=board["revision"],
        now=utc(now()),
        fingerprint=continuity.pin(repo.env),
        isolated=board["isolated"],
        alerts=board["alerts"],
        metrics=metrics,
        blockers=_blocked(repo, metrics),
        pending=board["pending"],
        last=board["last"],
        events=board["events"][-100:][::-1],
    )


def _report(repo):
    require(continuity.pin(repo.env) == repo.data.get("anchor_pin"), 409, "UNTRUSTED_KEY")
    board = _board(repo)
    require(board["events"], 409, "FAULT_STATE")
    doc = {k: board[k] for k in model.initial()}
    snapshot = state(repo)
    doc.update(
        format=model.VERSION,
        scope=model.SCOPE,
        simulated=True,
        field_signed=False,
        production_open=False,
        at=snapshot["now"],
        metrics=snapshot["metrics"],
        blockers=snapshot["blockers"],
        head=digest(board["events"][-1]) if board["events"] else "",
    )
    model.validate_report(doc)
    return sign(repo.env.anchor_sign, doc)


def _check_gate(repo, items):
    for code in _blocked(repo, _metrics(repo.env)):
        if code != "FAULT_ASSIST" or set(items) != {"stamp"}:
            raise Problem(409, code)


def _binding(repo, user):
    return dict(
        account=dict(username=user["username"], revision=user["revision"]),
        generation=repo.data["active"],
        switch=repo.data.get("switching", {}).get("revision", 0),
    )


def _probe(repo, board, items, user, reason):
    # A previously loaded component can change on disk while waiting for review.
    if repo.data.get("switching", {}).get("expected"):
        from pilot.switchboard import monitor

        monitor(repo)
    reconcile(repo)
    _check_gate(repo, items)
    pending = board["pending"]
    if pending:
        require(user["username"] != pending["actor"], 403, "FAULT_ACTOR")
        binding = board["binding"]
        require(
            repo.admin_valid(binding["account"]) and binding == _binding(repo, binding["account"]),
            409,
            "FAULT_CHANGED",
        )
    checks = {}
    for part in items:
        try:
            checks[part] = fault_runtime.probe(repo.env, part) is True
        except Exception:
            checks[part] = False
    require(board["revision"] == _board(repo)["revision"], 409, "FAULT_STALE")
    _check_gate(repo, items)
    stamp = now()
    if pending:
        require(pending["at"] <= utc(stamp) < pending["expires"], 409, "FAULT_EXPIRED")
        require(repo.admin_valid(board["binding"]["account"]), 409, "FAULT_CHANGED")
    require(repo.admin_valid(user), 409, "FAULT_CHANGED")
    op = ("recover" if pending else "probe") if all(checks.values()) else "failed"
    model.record(board, op, user["username"], reason, stamp, items, checks)
    if op == "probe":
        board["binding"] = _binding(repo, user)
    else:
        board.pop("binding", None)
    _commit(repo, board)


def handle(repo, req, user, data):
    path = req.url.path
    require(not req.query_params, 422, "FIELDS")
    if req.method == "GET" and path == "/fault/status":
        require(
            set(user["permissions"]).intersection(
                {"service", "risk", "manage", "approve", "accounts", "ops"}
            ),
            403,
            "ACCOUNT_DENIED",
        )
        return dict(
            simulated=True,
            isolated=_board(repo)["isolated"],
            now=utc(now()),
            assist_paused=switch_policy.suspended(repo.env, "assist"),
            stamp_paused=bool(_stamp_blocker(repo)),
        )
    require("accounts" in user["permissions"] and user["roles"] == ["ADMIN"], 403, "ACCOUNT_DENIED")
    expired = _expire(repo)
    if req.method == "GET" and path == "/fault/state":
        return state(repo)
    require(req.method == "POST" and path == "/fault/actions", 422, "FIELDS")
    op = model.validate_input(data)
    board = deepcopy(_board(repo))
    require(not expired or op != "recover", 409, "FAULT_EXPIRED")
    require(board["revision"] == data["revision"], 409, "FAULT_STALE")
    if op == "report":
        return _report(repo)
    actor = user["username"]
    reason = validate_reason(data["reason"])
    if op == "isolate":
        _stop(repo, board, data["components"], actor, reason)
    elif op == "probe":
        items = model.components(data["components"])
        require(set(items).issubset(board["isolated"]), 409, "FAULT_SCOPE")
        require(not board["pending"], 409, "FAULT_PENDING")
        _probe(repo, board, items, user, reason)
    else:
        pending = board["pending"]
        require(pending and pending["id"] == data["id"], 409, "FAULT_STALE")
        if op == "recover":
            _probe(repo, board, pending["components"], user, reason)
        else:
            model.record(board, "cancel", actor, reason, now(), pending["components"])
            board.pop("binding", None)
            _commit(repo, board)
    return state(repo)

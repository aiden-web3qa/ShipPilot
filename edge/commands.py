"""Local command journal. No scheduling happens until the transaction commits."""

import json
from uuid import uuid4

from core.common import Problem, digest, now, require, utc, validate
from edge.devices.scanner import validate_code
from edge.media.capture import tick
from edge.pilot import config
from edge.runtime import bump, event, load, store, transaction
from edge.scale import service
from edge.tare import grams


def session(path, station, sid, actor):
    with transaction(path) as c:
        row, d = load(c, sid)
        require(row["station"] == station and actor == d["actor"], 404, "SESSION_NOT_VISIBLE")
        return dict(
            session_id=sid,
            session_version=row["revision"],
            state=row["state"],
            weight_version=d.get("weight"),
            reading_g=grams(d.get("reading")),
            locked_g=grams(d.get("gross")) if d.get("weight") else None,
            net_g=grams(d.get("net")) if d.get("weight") else None,
            seal_ref=d.get("seal_ref"),
            views=d["views"],
            gaps=d["gaps"],
            issues=d["issues"],
        )


def expected(actual, want):
    if actual != want:
        raise Problem(409, "STALE_VERSION", version=actual)


def scan(c, sv, station, actor, b, op, target, t0, state):
    expected(state["revision"], b["station_version"])
    require(not sv.problems(station), 409, "SELF_CHECK_FAILED")
    require(state["boot_id"] == sv.local.boot, 409, "BOOT_CHANGED")
    tenant = state["tenant"]
    personal = getattr(sv.local, "identities", False)
    nowver = state["revision"] + 1
    active = c.execute(
        "select session_id from local_session where station=? and state in ('STARTING','RECORDING','CLOSING')",
        (station,),
    ).fetchone()
    if op == "acceptWaiting":
        pending = c.execute(
            "select * from scan_inbox where tenant=? and station=? and scan_id=? and state='WAITING'",
            (tenant, station, target),
        ).fetchone()
        require(pending and not active, 409, "NOT_WAITING_OR_OCCUPIED")
        info = json.loads(pending["payload"])
        if personal:
            require(info.pop("_actor", None) == actor, 404, "SCAN_NOT_VISIBLE")
        require(info["local_ticket_id"] == b["confirmed_ticket"], 409, "CHECK_PHYSICAL_TICKET")
        scan_id = target
        original = pending["tick_ms"]
    else:
        require(b["purpose"] == config()["stations"][station]["purpose"], 403, "STATION_PURPOSE")
        try:
            if b["scan_value"] is not None:
                validate_code(b["scan_value"])
        except ValueError as exc:
            raise Problem(422, "INVALID_BARCODE", "scan_value") from exc
        info = {
            name: b[name]
            for name in ("purpose", "scan_value", "source", "unreadable_reason", "local_ticket_id")
        }
        original = t0
        scan_id = str(uuid4())
    if personal:
        # Re-scanning a queued physical ticket is not a way to reassign it.
        require(
            not c.execute(
                """select 1 from scan_inbox where tenant=? and station=? and state='WAITING'
                   and json_extract(payload,'$.local_ticket_id')=?
                   and json_extract(payload,'$._actor') is not ?""",
                (tenant, station, info["local_ticket_id"], actor),
            ).fetchone(),
            409,
            "TICKET_USED",
        )
    # A waiting parcel is scoped to its original batch. Recheck the current
    # owner and live routing before accepting it, inside the same write lock
    # as session creation. Do not add trial metadata to the signed manifest.
    previous = info.pop("_trial", None)
    trial = None
    if admission := getattr(sv, "trial_admission", None):
        trial = admission(c, station, actor, info, op, previous, b["shift_ticket_id"])
    elif previous is not None:
        raise Problem(409, "TRIAL_WAITING")
    c.execute("update station_state set revision=? where tenant=? and station=?", (nowver, tenant, station))
    sid = None
    outcome = "STARTING"
    launch = None
    if active:
        row, old = load(c, active["session_id"])
        if personal:
            require(old["actor"] == actor, 409, "STATION_BUSY")
        same = old["scan"]["scan_value"] == info["scan_value"] and (
            info["scan_value"] is not None or old["scan"]["local_ticket_id"] == info["local_ticket_id"]
        )
        if same:
            outcome = "DUPLICATE"
            sid = row["session_id"]
            event(c, row, "DUPLICATE_SCAN", {"scan_id": scan_id})
        else:
            if hold := getattr(sv, "shift_guard", None):
                hold(c, station)
            outcome = "WAITING"
            if personal:
                info["_actor"] = actor
    else:
        if station == "RC-02" and personal:
            # The custody outbox is keyed by physical ticket, independently of
            # the recording. A new receiver cannot claim a previous box.
            require(
                not c.execute(
                    """select 1 from local_session join session_meta using(tenant,session_id)
                       where tenant=? and station=? and json_extract(data,'$.scan.local_ticket_id')=?
                       and json_extract(data,'$.actor') is not ?""",
                    (tenant, station, info["local_ticket_id"], actor),
                ).fetchone(),
                409,
                "TICKET_USED",
            )
        sid = str(uuid4())
        if admission := getattr(sv, "pilot_admission", None):
            admission(c, station, actor, sid)
        eid = str(uuid4())
        epoch = state["controller_epoch"]
        c.execute(
            "insert into local_session values(?,?,?,?,?,?,?,1,'STARTING')",
            (tenant, sid, station, eid, b["shift_ticket_id"], sv.local.boot, epoch),
        )
        data = dict(
            scan=info,
            recorded_at=utc(now()),
            config=sv.local.config_hash,
            actor=actor,
            issues=[],
            gaps=[],
            t0=t0,
            original_tick=original,
            views=[dict(camera_id=v, writing=False, last_frame_ms=None) for v in ("top", "side")],
        )
        if trial:
            data["trial_id"] = trial["id"]
        c.execute("insert into session_meta values(?,?,?)", (tenant, sid, json.dumps(data)))
        row, _ = load(c, sid)
        event(
            c,
            row,
            "START",
            dict(
                scan_id=scan_id,
                wait_ms=t0 - original,
                controller_epoch=epoch,
                ticket=info["local_ticket_id"],
                config=sv.local.config_hash,
                operator=actor,
            ),
            t0,
        )
        launch = (row, data)
    if op == "acceptWaiting":
        c.execute(
            "update scan_inbox set session_id=?,state='ACCEPTED' where tenant=? and scan_id=?",
            (sid, tenant, target),
        )
        result = dict(session_id=sid, station_version=nowver)
    else:
        payload = info if not trial else dict(info, _trial=trial)
        seq = c.execute(
            "select coalesce(max(seq),0)+1 from scan_inbox where tenant=? and station=?", (tenant, station)
        ).fetchone()[0]
        c.execute(
            "insert into scan_inbox values(?,?,?,?,?,?,?,?,?,?)",
            (
                tenant,
                scan_id,
                station,
                seq,
                b["command_id"],
                digest(b),
                outcome,
                t0,
                json.dumps(payload),
                sid,
            ),
        )
        result = dict(scan_id=scan_id, session_id=sid, station_version=nowver, outcome=outcome)
    return result, sid, launch


def session_action(c, sv, station, actor, b, sid):
    row, d = load(c, sid)
    require(
        row["station"] == station and actor == d["actor"] and row["ticket"] == b["shift_ticket_id"],
        404,
        "SESSION_NOT_VISIBLE",
    )
    expected(row["controller_epoch"], b["controller_epoch"])
    expected(sv.epoch(station), row["controller_epoch"])
    expected(row["revision"], b["session_version"])
    action = b["action"]
    require(
        row["state"] == "RECORDING" or (action == "ABORT" and row["state"] == "STARTING"),
        409,
        "NOT_RECORDING",
    )
    state = "RECORDING"
    if action == "ABORT":
        state = "ABORTED"
        event(
            c,
            row,
            "HANDOVER",
            dict(
                reason=b["reason"],
                operator=actor,
                ticket=d["scan"]["local_ticket_id"],
                place=config()["stations"][row["station"]]["slots"][0],
            ),
        )
    elif action == "REWEIGH":
        service.invalidate(c, row, d, b["reason"])
        d["reading"] = None
    elif action == "SET_TARE":
        service.set_tare(c, row, d, b)
    elif action == "SEAL":
        require(d.get("weight") == b["weight_version"], 409, "WEIGHT_CHANGED")
        require(
            not d["issues"] and not d["gaps"] and all(r["writing"] for r in d["views"]),
            409,
            "MEDIA_INCOMPLETE",
        )
        require(d.get("ref") and b["seal_ref"] and b["seal_ref"].strip(), 409, "TARE_OR_SEAL_REQUIRED")
        d["seal_ref"] = b["seal_ref"]
        state = "CLOSING"
    event(c, row, "ABORTED" if action == "ABORT" else action, b)
    bump(c, row, state)
    store(c, row, d)
    return dict(session_version=row["revision"], state=state), sid, None


def execute(sv, station, actor, paired, op, target, b, t0):
    fp = digest([station, actor, op, target, b])
    cmd = b["command_id"]
    token = ("DEMO", station)
    with sv.local.lock, transaction(sv.local.path) as c:
        gate = sv.local.gates.get(token)
        require(
            gate
            and gate.body
            and gate.body["shift_ticket_id"] == b["shift_ticket_id"]
            and gate.body["actor_id"] == actor,
            403,
            "WRONG_TICKET",
        )
        if op == "submitScan":
            require((b["source"] == "PAIRED") == paired, 403, "PAIRING_REQUIRED")
        saved = c.execute(
            "select * from local_result where tenant=? and command_id=?", ("DEMO", cmd)
        ).fetchone()
        if saved:
            require(saved["digest"] == fp, 409, "COMMAND_CONFLICT")
            return json.loads(saved["result"])
        action = b.get("action", "CAPTURE")
        allowed = "REWEIGH" if action == "SET_TARE" else action
        require(
            gate.allowed(allowed, actor, sv.local.boot, tick(), active=op == "sessionCommand"),
            403,
            "SHIFT_REQUIRED",
        )
        if op == "sessionCommand":
            result, sid, launch = session_action(c, sv, station, actor, b, target)
        else:
            state = c.execute("select * from station_state where tenant=? and station=?", token).fetchone()
            require(state, 403, "NO_STATION")
            result, sid, launch = scan(c, sv, station, actor, b, op, target, t0, state)
        validate(op + "Result", result)
        c.execute("insert into local_result values(?,?,?,?)", ("DEMO", cmd, fp, json.dumps(result)))
        if sid:
            c.execute(
                "insert into local_command values(?,?,?,?,?,'DONE',?)",
                ("DEMO", cmd, sid, op, fp, json.dumps(result)),
            )
    if launch:
        sv.start(*launch)
    if action in ("ABORT", "SEAL"):
        sv.stop(sid)
    return result

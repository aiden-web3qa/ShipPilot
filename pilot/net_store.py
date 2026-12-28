"""Transactional WH1 pilot dispatch, heartbeat and ordered station uploads.

The caller authenticates and opens one BEGIN IMMEDIATE transaction. A command,
its audit events and its retry record must either commit together or roll back.
A lease never expires into a new assignment. Only an explicit release or a
review after revocation can return uncertain work to a supervisor.
"""

import json
import re
from uuid import uuid4

from core.common import Problem, decode, digest, require
from pilot.fleet_model import PARCEL, STATIONS

TIMEOUT = 10
OFFLINE_SECONDS = 86400
CLOCK_SKEW = 90
ID = re.compile("[0-9a-f]{32}")
HEALTH = ("OK", "CAMERA", "SCALE", "SCANNER", "LOW_DISK", "STOPPED")
ACTIONS = {
    "assign": {"station", "parcel"},
    "transfer": {"station", "job", "reason"},
    "review": {"job", "reason"},
    "resume": {"job", "reason"},
    "claim": {"alert"},
    "close": {"alert", "reason"},
}
# RELEASED may await a supervisor while the physical lane takes other work.
ACTIVE = "stage in ('QUEUED','LEASED','CAPTURING','HOLD')"
_SCHEMA = (
    """create table if not exists net_lane(
        station text primary key, device text unique, last integer not null default 0,
        health text not null default 'UNBOUND', pending integer not null default 0,
        seq integer not null default 0, fingerprint text, response text)""",
    """create table if not exists net_binding(
        device text primary key, station text not null references net_lane(station), at integer not null)""",
    """create table if not exists net_log(
        revision integer primary key, at integer not null, actor text not null, station text not null,
        action text not null, detail text not null)""",
    """create table if not exists net_command(id text primary key, fingerprint text not null)""",
    """create table if not exists net_job(
        id text primary key, parcel text not null unique, station text not null references net_lane(station),
        stage text not null check(stage in ('QUEUED','LEASED','CAPTURING','HOLD','RELEASED','DONE')),
        at integer not null, revision integer not null references net_log(revision),
        device text references net_binding(device), leased integer, started integer, receipt text, media text)""",
    "create unique index if not exists net_one_job on net_job(station) where " + ACTIVE,
    "create index if not exists net_recent on net_job(revision)",
    """create table if not exists net_upload(
        id text primary key, job text not null references net_job(id), device text not null
        references net_binding(device), seq integer not null, op text not null,
        at integer not null, received integer not null, proof text, receipt text unique,
        unique(device,seq))""",
    """create table if not exists net_alert(
        id text primary key, station text not null references net_lane(station),
        code text not null, first integer not null, claimed text not null default '',
        cleared integer not null default 0, closed integer not null default 0)""",
    "create unique index if not exists net_open on net_alert(station,code) where closed=0",
)


def init(c):
    for statement in _SCHEMA:
        c.execute(statement)
    configured = {r["station"] for r in c.execute("select station from net_lane")}
    if not configured:
        require(not _revision(c), 503, "NET_STORE")
        for station in STATIONS:
            c.execute("insert into net_lane(station) values(?)", (station,))
    else:
        require(configured == set(STATIONS), 503, "NET_STORE")


def _revision(c):
    return c.execute("select ifnull(max(revision),0) from net_log").fetchone()[0]


def _log(c, now, actor, station, action, detail):
    return c.execute(
        "insert into net_log(at,actor,station,action,detail) values(?,?,?,?,?)",
        (now, actor, station, action, detail),
    ).lastrowid


def _lane(c, station):
    require(isinstance(station, str) and station in STATIONS, 422, "FIELDS")
    lane = c.execute("select * from net_lane where station=?", (station,)).fetchone()
    require(lane is not None, 503, "NET_STORE")
    return lane


def _active(c, station):
    return c.execute("select * from net_job where station=? and " + ACTIVE, (station,)).fetchone()


def _online(lane, now):
    return bool(lane["device"] and lane["last"] and 0 <= now - lane["last"] < TIMEOUT)


def _ready(c, lane, now):
    return bool(
        _online(lane, now)
        and lane["health"] == "OK"
        and not lane["pending"]
        and not c.execute(
            "select 1 from net_alert where station=? and closed=0", (lane["station"],)
        ).fetchone()
    )


def _signals(c, lane, now):
    station = lane["station"]
    if not lane["device"]:
        # An unconfigured lane has no heartbeat requirement.
        if not c.execute("select 1 from net_binding where station=?", (station,)).fetchone():
            return
        code = "REVOKED"
    elif not lane["last"]:
        return
    elif not _online(lane, now):
        code = "OFFLINE"
    else:
        code = lane["health"]
    active = {
        r["code"]: r for r in c.execute("select * from net_alert where station=? and closed=0", (station,))
    }
    if code != "OK" and code not in active:
        c.execute(
            "insert into net_alert(id,station,code,first) values(?,?,?,?)",
            (uuid4().hex, station, code, now),
        )
        _log(c, now, "system", station, "detect", code)
    for previous, alert in active.items():
        # Missing telemetry cannot prove that a device was repaired.
        # A different fault can mask the original one in the single health field.
        cleared = code == "OK"
        if cleared != bool(alert["cleared"]):
            c.execute("update net_alert set cleared=? where id=?", (cleared, alert["id"]))
            action = "clear" if cleared else "recur" if code == previous else "recheck"
            _log(c, now, "system", station, action, previous)


def tick(c, now):
    for lane in c.execute("select * from net_lane order by rowid"):
        _signals(c, lane, now)


def bind(c, station, device, now):
    lane = _lane(c, station)
    require(isinstance(device, str) and ID.fullmatch(device), 422, "FIELDS")
    require(
        not lane["device"]
        and not c.execute("select 1 from net_binding where device=?", (device,)).fetchone(),
        409,
        "NET_CONFLICT",
    )
    c.execute("insert into net_binding(device,station,at) values(?,?,?)", (device, station, now))
    c.execute("update net_lane set device=?,health='WAITING' where station=?", (device, station))
    _log(c, now, "system", station, "bind", "设备已绑定，等待首次心跳")


def revoke(c, station, now):
    lane = _lane(c, station)
    require(lane["device"], 409, "NET_CONFLICT")
    c.execute(
        """update net_lane set device=null,last=0,health='UNBOUND',pending=0,
                 seq=0,fingerprint=null,response=null where station=?""",
        (station,),
    )
    job = _active(c, station)
    detail = "已撤销工位凭据"
    hold = job and job["stage"] in ("LEASED", "CAPTURING")
    if hold:
        detail += " · " + job["parcel"] + " 中断待核对"
    rev = _log(c, now, "system", station, "revoke", detail)
    if hold:
        c.execute("update net_job set stage='HOLD', at=?, revision=? where id=?", (now, rev, job["id"]))
    _signals(c, _lane(c, station), now)


def fixture_pulse(c, station, now):
    """Refresh only a bound synthetic UI fixture. Never grant or acknowledge work."""
    require(_lane(c, station)["device"], 409, "NET_CONFLICT")
    c.execute("update net_lane set last=?,health='OK',pending=0 where station=?", (now, station))


def state(c, now):
    tick(c, now)
    stations = []
    for station, kind in STATIONS.items():
        lane = _lane(c, station)
        job = _active(c, station)
        stations.append(
            dict(
                station=station,
                kind=kind,
                device=lane["device"] or "",
                online=_online(lane, now),
                ready=not job and _ready(c, lane, now),
                health=lane["health"],
                pending=lane["pending"],
                last=lane["last"],
                job=job["id"] if job else "",
            )
        )
    jobs = [
        dict(r)
        for r in c.execute("""select id,parcel,station,stage,at,ifnull(receipt,'') as receipt
        from net_job where stage!='DONE' or id in (
            select id from net_job where stage='DONE' order by revision desc limit 100)
        order by revision desc""")
    ]
    alerts = [
        dict(dict(r), cleared=bool(r["cleared"]), closed=bool(r["closed"]))
        for r in c.execute(
            """select * from net_alert where closed=0 or rowid in (
           select rowid from net_alert where closed=1 order by rowid desc limit 64)
           order by rowid desc"""
        )
    ]
    events = [
        dict(r)
        for r in c.execute(
            "select at, actor, station, action, detail from net_log order by revision desc limit 200"
        )
    ]
    return dict(
        enabled=True,
        warehouse="WH1",
        simulated=True,
        production_open=False,
        revision=_revision(c),
        at=now,
        stations=stations,
        jobs=jobs,
        alerts=alerts,
        events=events,
    )


def _uint(value, minimum=0, maximum=2**53 - 1):
    return type(value) is int and minimum <= value <= maximum


def _fields(data, names):
    require(isinstance(data, dict) and set(data) == set(names), 422, "FIELDS")


def _ids(data, keys):
    for key in keys:
        require(isinstance(data[key], str) and ID.fullmatch(data[key]), 422, "FIELDS")


def _command(data):
    require(
        isinstance(data, dict) and isinstance(data.get("action"), str) and data["action"] in ACTIONS,
        422,
        "FIELDS",
    )
    op = data["action"]
    _fields(data, ACTIONS[op] | {"id", "revision", "action"})
    _ids(data, {"id", "job", "alert"}.intersection(data))
    require(_uint(data["revision"]), 422, "FIELDS")
    if "station" in data:
        require(isinstance(data["station"], str) and data["station"] in STATIONS, 422, "FIELDS")
    if "reason" in data:
        reason = data["reason"]
        require(
            isinstance(reason, str)
            and reason.isprintable()
            and 4 <= len(reason.strip()) <= len(reason) <= 120,
            422,
            "FIELDS",
        )
    if op == "assign":
        require(isinstance(data["parcel"], str) and PARCEL.fullmatch(data["parcel"]), 422, "FIELDS")
    return op


def _available(c, station, now):
    require(not _active(c, station), 409, "NET_BUSY")
    require(_ready(c, _lane(c, station), now), 409, "NET_BLOCKED")


def _dispatch(c, actor, data, now):
    op = data["action"]
    if op == "assign":
        station, parcel = data["station"], data["parcel"]
        require(
            not c.execute("select 1 from net_job where parcel=?", (parcel,)).fetchone(), 409, "NET_CONFLICT"
        )
        _available(c, station, now)
        require(
            c.execute("select count(*) from net_job where stage!='DONE'").fetchone()[0] < 256,
            409,
            "NET_BUSY",
        )
        rev = _log(c, now, actor, station, op, parcel)
        c.execute(
            "insert into net_job(id,parcel,station,stage,at,revision) values(?,?,?,'QUEUED',?,?)",
            (uuid4().hex, parcel, station, now, rev),
        )
        return
    job = c.execute("select * from net_job where id=?", (data["job"],)).fetchone()
    require(job, 409, "NET_STAGE")
    station = job["station"]
    detail = job["parcel"]
    if op == "review":
        require(job["stage"] == "HOLD", 409, "NET_STAGE")
        stage = "RELEASED"
    else:
        if op == "transfer":
            require(job["stage"] in ("QUEUED", "RELEASED"), 409, "NET_STAGE")
            target = data["station"]
            require(station != target and STATIONS[station] == STATIONS[target], 409, "NET_CONFLICT")
            detail += f" · {station} → {target}"
            station = target
        else:
            require(job["stage"] == "RELEASED", 409, "NET_STAGE")
        _available(c, station, now)
        stage = "QUEUED"
    rev = _log(c, now, actor, station, op, detail + " · " + data["reason"].strip())
    c.execute(
        """update net_job set station=?,stage=?,at=?,revision=?,device=null,
                 leased=null,started=null where id=?""",
        (station, stage, now, rev, job["id"]),
    )


def _incident(c, actor, data, now):
    ident = data["alert"]
    alert = c.execute("select * from net_alert where id=? and closed=0", (ident,)).fetchone()
    require(alert, 409, "NET_ALERT")
    detail = alert["code"]
    if data["action"] == "claim":
        require(alert["claimed"] != actor, 409, "NET_OWNER")
        if alert["claimed"]:
            detail += " · " + alert["claimed"] + " → " + actor
        c.execute("update net_alert set claimed=? where id=?", (actor, ident))
    else:
        require(alert["claimed"] == actor, 403, "NET_OWNER")
        require(alert["cleared"], 409, "NET_ALERT")
        c.execute("update net_alert set closed=1 where id=?", (ident,))
        detail += " · " + data["reason"].strip()
    _log(c, now, actor, alert["station"], data["action"], detail)


def action(c, actor, data, now):
    op = _command(data)
    key = data["id"]
    fingerprint = digest([actor, data])
    prior = c.execute("select fingerprint from net_command where id=?", (key,)).fetchone()
    if prior:
        require(prior["fingerprint"] == fingerprint, 409, "NET_CONFLICT")
        return dict(state(c, now), replayed=True)
    tick(c, now)
    require(data["revision"] == _revision(c), 409, "NET_STALE")
    if op in ("claim", "close"):
        _incident(c, actor, data, now)
    else:
        _dispatch(c, actor, data, now)
    c.execute("insert into net_command(id,fingerprint) values(?,?)", (key, fingerprint))
    return dict(state(c, now), replayed=False)


def validate_report(data):
    _fields(data, ("seq", "health", "pending", "event"))
    require(_uint(data["seq"], 1) and _uint(data["pending"]) and data["health"] in HEALTH, 422, "FIELDS")
    event = data["event"]
    if event is None:
        return
    _fields(event, ("id", "job", "op", "at", "proof"))
    _ids(event, ("id", "job"))
    require(event["op"] in ("start", "finish", "release") and _uint(event["at"], 1), 422, "FIELDS")
    proof = event["proof"]
    if event["op"] == "finish":
        _fields(proof, ("weight_g", "frames", "sha256"))
        require(
            _uint(proof["weight_g"], 1, 100000)
            and _uint(proof["frames"], 1, 10000000)
            and isinstance(proof["sha256"], str)
            and re.fullmatch("[0-9a-f]{64}", proof["sha256"]),
            422,
            "FIELDS",
        )
    else:
        require(proof is None, 422, "FIELDS")


def _receipt(c, job, seq, event_id, received, sample_sha):
    """Derive a stable reference to the central records, not a third-party signature."""
    binding = c.execute("select * from net_binding where device=?", (job["device"],)).fetchone()
    start = c.execute(
        """select * from net_upload where device=? and job=? and seq<?
                       order by seq desc limit 1""",
        (job["device"], job["id"], seq),
    ).fetchone()
    require(
        binding
        and binding["station"] == job["station"]
        and start
        and start["op"] == "start"
        and all(isinstance(value, str) and ID.fullmatch(value) for value in (start["id"], event_id))
        and start["at"] == job["started"]
        and start["proof"] is None
        and start["receipt"] is None
        and all(
            _uint(i, 1)
            for i in (binding["at"], job["leased"], start["received"], start["seq"], received, seq)
        )
        and binding["at"] <= job["leased"] <= start["received"] <= received,
        409,
        "NET_PROOF",
    )
    return digest(
        dict(
            format="net-receipt/1",
            bound=binding["at"],
            leased=job["leased"],
            start=dict(start),
            seq=seq,
            id=event_id,
            received=received,
            sha256=sample_sha,
            media=job["media"],
        )
    )[:32]


def verify(c, receipt):
    """Follow a simulated receipt through binding, job, events, proof and audit entry."""
    require(isinstance(receipt, str) and ID.fullmatch(receipt), 422, "FIELDS")
    end = c.execute("select * from net_upload where receipt=?", (receipt,)).fetchone()
    require(end, 404, "NET_RECEIPT")
    job = c.execute("select * from net_job where id=?", (end["job"],)).fetchone()
    require(
        job
        and job["stage"] == "DONE"
        and job["receipt"] == receipt
        and end["op"] == "finish"
        and job["device"] == end["device"]
        and all(isinstance(v, str) and ID.fullmatch(v) for v in (job["device"], job["id"]))
        and isinstance(job["parcel"], str)
        and PARCEL.fullmatch(job["parcel"])
        and job["at"] == end["received"]
        and job["station"] in STATIONS
        and _uint(job["started"], 1)
        and _uint(end["at"], 1)
        and job["started"] <= end["at"]
        and _uint(end["received"], 1)
        and end["at"] <= end["received"] + CLOCK_SKEW,
        409,
        "NET_PROOF",
    )
    log = c.execute("select * from net_log where revision=?", (job["revision"],)).fetchone()
    require(
        log
        and log["action"] == "finish"
        and log["actor"] == log["station"] == job["station"]
        and log["at"] == job["at"]
        and log["detail"] == job["parcel"] + " · " + receipt,
        409,
        "NET_PROOF",
    )
    try:
        body = decode(end["proof"])
    except (Problem, TypeError) as exc:
        raise Problem(409, "NET_PROOF") from exc
    require(
        isinstance(body, dict)
        and _uint(body.get("at"), 1)
        and _uint(body.get("weight_g"), 1, 100000)
        and _uint(body.get("frames"), 1, 10000000),
        409,
        "NET_PROOF",
    )
    sample = _sample(job, end["at"], body)
    sha = digest(sample)
    require(
        body == dict(sample, sha256=sha)
        and body["simulated"] is True
        and _receipt(c, job, end["seq"], end["id"], end["received"], sha) == receipt,
        409,
        "NET_PROOF",
    )
    return dict(
        verified=True,
        simulated=True,
        production_open=False,
        warehouse="WH1",
        station=job["station"],
        parcel=job["parcel"],
        receipt=receipt,
        sha256=sha,
        weight_g=body["weight_g"],
        frames=body["frames"],
        at=end["at"],
        received=end["received"],
    )


def _sample(job, at, proof):
    return dict(
        format="net-sample/1",
        station=job["station"],
        device=job["device"],
        job=job["id"],
        parcel=job["parcel"],
        at=at,
        weight_g=proof["weight_g"],
        frames=proof["frames"],
        simulated=True,
    )


def _upload(c, lane, seq, event, now):
    device, station = lane["device"], lane["station"]
    require(
        not c.execute("select 1 from net_upload where id=?", (event["id"],)).fetchone(), 409, "NET_CONFLICT"
    )
    job = _active(c, station)
    require(job and job["id"] == event["job"] and job["device"] == device, 409, "NET_STAGE")
    op, at = event["op"], event["at"]
    require(
        at >= job["leased"] - CLOCK_SKEW and at <= now + CLOCK_SKEW and at >= (job["started"] or 0),
        409,
        "NET_TIME",
    )
    detail = job["parcel"]
    receipt = None
    proof = None
    started = job["started"]
    if op == "start":
        require(job["stage"] == "LEASED", 409, "NET_STAGE")
        # Use the previous authenticated contact. This packet cannot extend its own window.
        require(at < lane["last"] + OFFLINE_SECONDS, 409, "NET_TIME")
        started = at
        stage = "CAPTURING"
    elif op == "release":
        require(job["stage"] in ("LEASED", "CAPTURING"), 409, "NET_STAGE")
        stage = "RELEASED"
    else:
        require(job["stage"] == "CAPTURING", 409, "NET_STAGE")
        stage = "DONE"
        sample = _sample(job, at, event["proof"])
        require(digest(sample) == event["proof"]["sha256"], 422, "NET_PROOF")
        proof = json.dumps(dict(sample, sha256=event["proof"]["sha256"]), sort_keys=True)
        receipt = _receipt(c, job, seq, event["id"], now, event["proof"]["sha256"])
        detail += " · " + receipt
    rev = _log(c, now, station, station, op, detail)
    c.execute(
        "insert into net_upload(id,job,device,seq,op,at,received,proof,receipt) values(?,?,?,?,?,?,?,?,?)",
        (event["id"], job["id"], device, seq, op, at, now, proof, receipt),
    )
    c.execute(
        "update net_job set stage=?,at=?,revision=?,started=?,receipt=? where id=?",
        (stage, now, rev, started, receipt, job["id"]),
    )
    return receipt


def _pull(c, station, now):
    job = _active(c, station)
    if not job:
        return None
    lane = _lane(c, station)
    stage = job["stage"]
    if stage == "QUEUED" and _ready(c, lane, now):
        rev = _log(c, now, "system", station, "lease", job["parcel"])
        c.execute(
            "update net_job set stage='LEASED',at=?,revision=?,device=?,leased=? where id=?",
            (now, rev, lane["device"], now, job["id"]),
        )
        stage = "LEASED"
    elif stage not in ("LEASED", "CAPTURING") or job["device"] != lane["device"]:
        return None
    return dict(id=job["id"], parcel=job["parcel"], stage=stage)


def sync(c, station, device, data, now):
    lane = _lane(c, station)
    require(device and device == lane["device"], 403, "NET_AUTH")
    validate_report(data)
    fingerprint = digest(data)
    seq = data["seq"]
    if seq == lane["seq"]:
        require(lane["fingerprint"] == fingerprint, 409, "NET_SEQUENCE")
        # A lost response can be recovered but cannot keep an absent device online.
        return json.loads(lane["response"])
    require(seq == lane["seq"] + 1, 409, "NET_SEQUENCE")
    require(now >= lane["last"], 409, "NET_TIME")
    # Observe any missed interval even if no supervisor was watching the dashboard.
    _signals(c, lane, now)
    event = data["event"]
    receipt = _upload(c, lane, seq, event, now) if event else None
    c.execute(
        "update net_lane set last=?,health=?,pending=? where station=?",
        (now, data["health"], data["pending"], station),
    )
    _signals(c, _lane(c, station), now)
    response = dict(
        station=station,
        device=device,
        seq=seq,
        at=now,
        ack=event["id"] if event else None,
        job=_pull(c, station, now),
        simulated=True,
    )
    if receipt:
        response["receipt"] = receipt
    c.execute(
        "update net_lane set seq=?,fingerprint=?,response=? where station=?",
        (seq, fingerprint, json.dumps(response), station),
    )
    return response

"""Local four-station drill. The repository serializes and commits each transition.

Only a simulation job is reserved here. No calls to order creation, device capture,
admission or receipt APIs are made from this module.
"""

import re
from copy import deepcopy
from datetime import datetime, timedelta
from uuid import uuid4

from core.common import digest, require, utc

STATIONS = {"ST-03": "SHIP", "ST-04": "SHIP", "RC-02": "RETURN", "RC-03": "RETURN"}
PRIMARY = {"SHIP": "ST-03", "RETURN": "RC-02"}
DEVICES = ("top", "side", "scanner", "scale")
SCENARIOS = ("NORMAL", "OFFLINE", "CAMERA", "LOW_DISK", "BACKLOG", "SCANNER", "SCALE")
SIGNALS = {"PROTECTED", "PAUSED", "UNAVAILABLE", "DEVICE", *SCENARIOS[2:]}
ACTIONS = {
    "scenario": {"station", "scenario"},
    "assign": {"station", "parcel"},
    "start": {"job"},
    "finish": {"job"},
    "review": {"job", "reason"},
    "transfer": {"job", "station", "reason"},
    "claim": {"alert"},
    "close": {"alert", "reason"},
}
PARCEL = re.compile("[A-Z0-9][A-Z0-9-]{2,39}")
TIMEOUT = timedelta(seconds=10)
SAMPLE = timedelta(seconds=3)
MAX_PARCELS = 4096
MAX_JOBS = 100
MAX_CLOSED = 64
MAX_EVENTS = 200


def _sample(owner="", *, available=True):
    return dict(
        owner=owner,
        busy=False,
        pending=0,
        free_mb=8192 if available else 0,
        devices=dict.fromkeys(DEVICES, available),
        issues=[] if available else ["UNAVAILABLE"],
    )


def new(stamp):
    at = utc(stamp)
    return dict(
        revision=0,
        sampled=at,
        jobs=[],
        seen={},
        alerts=[],
        events=[],
        stations={
            key: dict(
                station=key,
                kind=kind,
                primary=key == PRIMARY[kind],
                heartbeat=at,
                scenario="NORMAL",
                online=True,
                **_sample(),
            )
            for key, kind in STATIONS.items()
        },
        signals={key: _sample() for key in PRIMARY.values()},
    )


def _record(board, at, actor, action, station, detail):
    board["revision"] += 1
    events = board["events"]
    events.insert(0, dict(at=at, actor=actor, action=action, station=station, detail=detail))
    del events[MAX_EVENTS:]


def _checked(row, fallback):
    # A partial sample is not a healthy heartbeat. Do not persist raw driver output.
    if not (
        isinstance(row, dict)
        and isinstance(row.get("owner"), str)
        and type(row.get("busy")) is bool
        and all(type(row.get(k)) is int and 0 <= row[k] <= 2**52 for k in ("pending", "free_mb"))
        and isinstance(row.get("issues"), list)
        and all(isinstance(k, str) and k in SIGNALS for k in row["issues"])
        and isinstance(row.get("devices"), dict)
        and all(type(row["devices"].get(k)) is bool for k in DEVICES)
    ):
        return _sample(fallback, available=False)
    return dict(
        owner=row["owner"],
        busy=row["busy"],
        free_mb=row["free_mb"],
        pending=row["pending"],
        issues=sorted(set(row["issues"])),
        devices={k: row["devices"][k] for k in DEVICES},
    )


def _elapsed(at, since):
    return datetime.fromisoformat(at) - datetime.fromisoformat(since)


def _telemetry(board, site, at):
    source = board["signals"][PRIMARY[site["kind"]]]
    sensor = deepcopy(source) if site["primary"] else _sample(source["owner"])
    scenario = site["scenario"]
    if scenario != "OFFLINE":
        site["heartbeat"] = at
    site["online"] = _elapsed(at, site["heartbeat"]) < TIMEOUT
    faults = set(sensor["issues"])
    if not site["online"]:
        faults.add("OFFLINE")
    if scenario in SCENARIOS[2:]:
        faults.add(scenario)
    if scenario == "CAMERA":
        sensor["devices"]["top"] = False
    elif scenario in ("SCALE", "SCANNER"):
        sensor["devices"][scenario.lower()] = False
    elif scenario == "LOW_DISK":
        sensor["free_mb"] = min(sensor["free_mb"], 256)
    elif scenario == "BACKLOG":
        sensor["pending"] += 10
    if not site["online"]:
        sensor["devices"] = dict.fromkeys(DEVICES, False)
    elif "UNAVAILABLE" not in faults:
        for name, ok in sensor["devices"].items():
            if not ok:
                faults.add("CAMERA" if name in ("top", "side") else name.upper())
    # The station tile shows the first signal. Never mask a stop with a backlog warning.
    sensor["issues"] = sorted(faults, key=lambda code: (code == "BACKLOG", code))
    site.update(sensor)


def _open(board, station):
    return {a["code"]: a for a in board["alerts"] if a["station"] == station and not a["closed"]}


def _alerts(board, site, at):
    station = site["station"]
    active = _open(board, station)
    for code in site["issues"]:
        alert = active.get(code)
        if not alert:
            board["alerts"].insert(
                0,
                dict(
                    id=uuid4().hex,
                    station=station,
                    code=code,
                    level="WARN" if code == "BACKLOG" else "STOP",
                    first=at,
                    last=at,
                    count=1,
                    owner=site["owner"],
                    claimed="",
                    cleared=False,
                    closed=False,
                ),
            )
            _record(board, at, "system", "detect", station, code)
        elif alert["cleared"] or _elapsed(at, alert["last"]) >= SAMPLE:
            # Identical requests within the same sampling window are one observation.
            if alert["cleared"]:
                _record(board, at, "system", "recur", station, code)
            alert.update(cleared=False, last=at, count=alert["count"] + 1)
    for code, alert in active.items():
        alert["owner"] = site["owner"]
        if not site["online"] or "UNAVAILABLE" in site["issues"]:
            # An unreadable source cannot certify the end of any open incident.
            if alert["cleared"]:
                alert["cleared"] = False
                _record(board, at, "system", "recheck", station, code)
            continue
        if code not in site["issues"] and not alert["cleared"]:
            alert["cleared"] = True
            _record(board, at, "system", "clear", station, code)


def _job_at(board, station):
    return next((j for j in board["jobs"] if j["station"] == station and j["stage"] != "DONE"), None)


def _update(board, job, stage, actor, station, at):
    job.update(stage=stage, station=station, at=at, actor=actor)
    board["jobs"].remove(job)
    board["jobs"].insert(0, job)


def _hold(board, site, at, reason):
    job = _job_at(board, site["station"])
    if job and job["stage"] == "CAPTURING":
        _update(board, job, "HOLD", "system", site["station"], at)
        _record(board, at, "system", "hold", site["station"], job["parcel"] + " · " + reason)


def _interrupt(board, at, station=None):
    for site in board["stations"].values():
        if station and site["station"] != station:
            continue
        job = _job_at(board, site["station"])
        if not job or job["stage"] != "CAPTURING":
            continue
        _hold(board, site, at, "OFFLINE")
        # Record a lost observation even if an immediate restart sees healthy devices.
        if "OFFLINE" not in site["issues"]:
            site["issues"].append("OFFLINE")
            _alerts(board, site, at)
            if site["scenario"] != "OFFLINE" or _elapsed(at, site["heartbeat"]) < TIMEOUT:
                site["issues"].remove("OFFLINE")
                _alerts(board, site, at)


def interrupt(board, stamp, station=None):
    """Called during service restart, even if the watchdog interval has not elapsed."""
    revision = board["revision"]
    _interrupt(board, utc(stamp), station)
    return board["revision"] != revision


def _sync(board, site, at):
    _telemetry(board, site, at)
    _alerts(board, site, at)
    stops = [code for code in site["issues"] if code != "BACKLOG"]
    if stops or site["busy"]:
        _hold(board, site, at, stops[0] if stops else "BUSY")


def tick(board, signals, stamp):
    """Reconcile live samples. A healthy heartbeat does not invalidate a pending action."""
    at = utc(stamp)
    elapsed = _elapsed(at, board["sampled"])
    require(elapsed >= timedelta(), 409, "FLEET_STALE")
    revision = board["revision"]
    if elapsed >= TIMEOUT:
        _interrupt(board, at)
    for key in PRIMARY.values():
        raw = signals.get(key) if isinstance(signals, dict) else None
        board["signals"][key] = _checked(raw, board["signals"][key]["owner"])
    for site in board["stations"].values():
        _sync(board, site, at)
    board["sampled"] = at
    return board["revision"] != revision


def _ready(board, site):
    return not site["busy"] and site["online"] and not site["issues"] and not _open(board, site["station"])


def _available(board, station):
    site = board["stations"][station]
    require(not site["busy"] and not _job_at(board, station), 409, "FLEET_BUSY")
    require(_ready(board, site), 409, "FLEET_BLOCKED")
    return site


def _validate(data):
    require(isinstance(data, dict), 422, "FIELDS")
    action = data.get("action")
    require(
        isinstance(action, str) and action in ACTIONS and set(data) == ACTIONS[action] | {"action"},
        422,
        "FIELDS",
    )
    require(all(isinstance(v, str) for v in data.values()), 422, "FIELDS")
    if "station" in data:
        require(data["station"] in STATIONS, 422, "FIELDS")
    if action == "scenario":
        require(data["scenario"] in SCENARIOS, 422, "FIELDS")
    if action == "assign":
        require(PARCEL.fullmatch(data["parcel"]), 422, "FLEET_PARCEL")
    if "reason" in data:
        value = data["reason"]
        require(value.isprintable() and 4 <= len(value.strip()) <= len(value) <= 120, 422, "FIELDS")
    for key in ("job", "alert"):
        if key in data:
            require(re.fullmatch("[0-9a-f]{32}", data[key]), 422, "FIELDS")
    return action


def _assign(board, data, actor, at):
    parcel, station = data["parcel"], data["station"]
    token = digest(parcel)
    require(token not in board["seen"], 409, "FLEET_CONFLICT")
    require(len(board["seen"]) < MAX_PARCELS, 409, "FLEET_LIMIT")
    site = _available(board, station)
    job = dict(
        id=uuid4().hex,
        parcel=parcel,
        kind=site["kind"],
        station=station,
        stage="ASSIGNED",
        at=at,
        actor=actor,
    )
    board["seen"][token] = job["id"]
    board["jobs"].insert(0, job)
    if len(board["jobs"]) > MAX_JOBS:
        oldest = next(j for j in reversed(board["jobs"]) if j["stage"] == "DONE")
        board["jobs"].remove(oldest)
    _record(board, at, actor, "assign", station, parcel)


def _move(board, data, actor, at):
    op = data["action"]
    job: dict = next((j for j in board["jobs"] if j["id"] == data["job"]), {})
    require(job, 409, "FLEET_STAGE")
    station = job["station"]
    site = board["stations"][station]
    detail = job["parcel"]
    if op == "transfer":
        require(job["stage"] == "ASSIGNED", 409, "FLEET_STAGE")
        require(
            data["station"] != station and STATIONS[data["station"]] == job["kind"], 409, "FLEET_CONFLICT"
        )
        _available(board, data["station"])
        detail += " · " + station + " → " + data["station"] + " · " + data["reason"].strip()
        station = data["station"]
        stage = "ASSIGNED"
    elif op == "review":
        require(job["stage"] == "HOLD", 409, "FLEET_STAGE")
        detail += " · " + data["reason"].strip()
        stage = "ASSIGNED"
    elif op == "start":
        require(job["stage"] == "ASSIGNED", 409, "FLEET_STAGE")
        require(_ready(board, site), 409, "FLEET_BLOCKED")
        stage = "CAPTURING"
    else:
        require(job["stage"] == "CAPTURING", 409, "FLEET_STAGE")
        # A backlog prevents new work, but finishing an existing capture is safer than discarding it.
        require(not site["busy"] and not set(site["issues"]) - {"BACKLOG"}, 409, "FLEET_BLOCKED")
        stage = "DONE"
    _update(board, job, stage, actor, station, at)
    _record(board, at, actor, op, station, detail)


def _ack(board, data, actor, at):
    op = data["action"]
    item: dict = next((a for a in board["alerts"] if a["id"] == data["alert"]), {})
    require(item and not item["closed"], 409, "FLEET_ALERT")
    detail = item["code"]
    if op == "claim":
        require(item["claimed"] != actor, 409, "FLEET_OWNER")
        if item["claimed"]:
            detail += " · " + item["claimed"] + " → " + actor
        item["claimed"] = actor
    else:
        require(item["claimed"] == actor, 403, "FLEET_OWNER")
        require(
            item["cleared"] and item["code"] not in board["stations"][item["station"]]["issues"],
            409,
            "FLEET_ALERT",
        )
        item["closed"] = True
        detail += " · " + data["reason"].strip()
        closed = [a for a in board["alerts"] if a["closed"]]
        if len(closed) > MAX_CLOSED:
            board["alerts"].remove(closed[-1])
    _record(board, at, actor, op, item["station"], detail)


def act(board, data, actor, stamp):
    """The authenticated caller strips the request ID and verifies its revision under lock."""
    action = _validate(data)
    at = utc(stamp)
    require(at >= board["sampled"], 409, "FLEET_STALE")
    if action == "scenario":
        site = board["stations"][data["station"]]
        site["scenario"] = data["scenario"]
        _record(board, at, actor, action, site["station"], site["scenario"])
        _sync(board, site, at)
    elif action == "assign":
        _assign(board, data, actor, at)
    elif action in ("claim", "close"):
        _ack(board, data, actor, at)
    else:
        _move(board, data, actor, at)


def view(board, stamp):
    """Return independent JSON data. Do not expose raw source signals or deduplication keys."""
    stations = []
    for key in STATIONS:
        site = board["stations"][key]
        job = _job_at(board, key)
        spare = next((s for s, k in STATIONS.items() if k == site["kind"] and s != key), "")
        available = _ready(board, board["stations"][spare]) and not _job_at(board, spare)
        stations.append(
            dict(
                site,
                job=job["id"] if job else "",
                ready=_ready(board, site),
                busy=bool(site["busy"] or job),
                standby=spare if available else "",
            )
        )
    return deepcopy(
        dict(
            revision=board["revision"],
            stations=stations,
            jobs=board["jobs"],
            alerts=board["alerts"],
            events=board["events"],
        )
    )

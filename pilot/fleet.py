"""Scoped WH1 dispatch rehearsal. Readers, commands, restarts and backups share env.freeze."""

import re
import threading
from copy import deepcopy

from core.common import Problem, digest, now, require, utc
from pilot import fleet_model as model
from pilot import fleet_signals, switch_policy

VERSION = "fleet/1"
SAMPLE_SECONDS = 3
RECEIPTS = 512
KEY = re.compile("[0-9a-f]{32}")


def writable(repo, stamp):
    switch = repo.data.get("switching", {})
    pending = repo.data.get("pending")
    return not (
        repo.data.get("protection")
        or (pending and pending["expires"] > utc(stamp))
        or switch_policy.isolated(switch)
        or switch_policy.draining(switch)
        or "service" in switch.get("paused", ())
        or getattr(repo.env, "paused", False)
    )


def _validate(data):
    action = data.get("action")
    require(isinstance(action, str) and action in model.ACTIONS, 422, "FIELDS")
    fields = model.ACTIONS[action]
    require(
        set(data) == fields | {"id", "action", "revision"}
        and type(data["revision"]) is int
        and 0 <= data["revision"] < 2**53
        and isinstance(data["id"], str)
        and KEY.fullmatch(data["id"])
        and all(
            isinstance(data[k], str) and data[k].isprintable() and 0 < len(data[k]) <= 120 for k in fields
        ),
        422,
        "FIELDS",
    )
    return {k: data[k] for k in fields | {"action"}}


def _write(repo, value):
    old = repo.data.get("fleet")
    repo.data["fleet"] = value
    try:
        repo.save()
    except Exception as exc:
        if old is None:
            del repo.data["fleet"]
        else:
            repo.data["fleet"] = old
        raise Problem(503, "FLEET_UNAVAILABLE") from exc


def _feed(repo, signals, previous):
    folder = getattr(repo, "station_feed", None)
    if folder is None:
        return None
    from pilot.fleet_link import read_status

    packet = read_status(folder)
    if previous and packet["state"] not in {"UNAVAILABLE", "STALE"}:
        if (
            packet["seq"] < previous["seq"]
            or packet["at"] < previous["at"]
            or (packet["seq"] == previous["seq"] and digest(packet) != previous["digest"])
        ):
            from pilot.fleet_link import unavailable

            packet = unavailable()
    primary = signals["ST-03"]
    alerts = set(primary["issues"])
    if packet["state"] in {"UNAVAILABLE", "STALE"}:
        alerts.add("UNAVAILABLE")
    else:
        primary["free_mb"] = min(primary["free_mb"], packet["free_mb"])
        if packet["free_mb"] < 1074:
            alerts.add("LOW_DISK")
        primary["busy"] |= packet["busy"] or packet["state"] == "PAUSED"
        if packet["hold"]:
            alerts.add("PROTECTED")
        if packet["state"] in {"STOPPED", "OFFLINE"}:
            alerts.add("DEVICE")
        elif packet["state"] in {"STARTING", "VERIFYING"}:
            primary["busy"] = True
    primary["issues"] = sorted(alerts)
    return packet


def _sample(repo):
    # Include time spent probing the sources in the watchdog interval.
    signals = fleet_signals.collect(repo)
    previous = repo.data.get("fleet")
    prior = (previous or {}).get("last_feed")
    feed = _feed(repo, signals, prior)
    stamp = now()
    # Never carry jobs from an old business generation into the restored warehouse.
    if previous is not None:
        require(previous["version"] == VERSION, 503, "FLEET_UNAVAILABLE")
    booting = not getattr(repo, "fleet_started", False)
    changed = previous is None or previous["generation"] != repo.data["active"]
    if changed:
        board = model.new(stamp)
        archived = []
        if previous is not None:
            old = previous["board"]
            board["revision"] = old["revision"] + 1
            archived = [
                {"at": utc(stamp), "generation": previous["generation"], "board": old},
                *previous.get("archive", [])[:1],
            ]
        value = dict(
            version=VERSION, generation=repo.data["active"], board=board, commands=[], archive=archived
        )
    else:
        value = {**previous, "board": deepcopy(previous["board"])}
        board = value["board"]
        if booting:
            model.interrupt(board, stamp)
    if feed is not None and feed["state"] not in {"STALE", "UNAVAILABLE"}:
        if prior and (feed["boot"], feed["epoch"]) != (prior["boot"], prior["epoch"]):
            model.interrupt(board, stamp, "ST-03")
        value["last_feed"] = {k: feed[k] for k in ("at", "seq", "boot", "epoch")} | {"digest": digest(feed)}
    model.tick(board, signals, stamp)
    if changed or booting or board["revision"] != previous["board"]["revision"]:
        _write(repo, value)
    else:
        # Heartbeat/occurrence changes alone need no disk write or approval invalidation.
        repo.data["fleet"] = value
    repo.fleet_started = True
    return value, signals, feed, stamp


def _observe(repo):
    try:
        return _sample(repo)
    except Exception as exc:
        # A lost observation must not be followed by an unqualified finish.
        repo.fleet_started = False
        if isinstance(exc, Problem):
            raise
        raise Problem(503, "FLEET_UNAVAILABLE") from exc


def _loop(repo):
    while not repo.stopped.wait(SAMPLE_SECONDS):
        with repo.env.freeze:
            if repo.stopped.is_set():
                return
            try:
                _observe(repo)
            except Problem:
                # A failed cycle cannot refresh a heartbeat. On the next cycle
                # the model recognises a gap and blocks uncertain captures.
                continue


def start(repo):
    """Called before serving a restored repository or on first authorised read."""
    if getattr(repo, "fleet_timer", None) is None:
        repo.fleet_started = False
        repo.fleet_timer = threading.Thread(target=_loop, args=(repo,), name="WH1-monitor", daemon=True)
        repo.fleet_timer.start()


def handle(repo, req, user, data):
    require("manage" in user["permissions"], 403, "ACCESS_DENIED")
    require(not req.query_params, 422, "FIELDS")
    read = req.method == "GET" and req.url.path == "/fleet/state"
    require(read or (req.method == "POST" and req.url.path == "/fleet/actions"), 422, "FIELDS")
    command = {} if read else _validate(data)
    require(not repo.stopped.is_set(), 503, "FLEET_UNAVAILABLE")
    start(repo)
    value, signals, feed, stamp = _observe(repo)
    can_write = writable(repo, stamp)
    board = value["board"]
    replayed = False
    if not read:
        actor = user["username"]
        fingerprint = digest([actor, data])
        prior = next((c for c in value["commands"] if c["id"] == data["id"]), None)
        if prior:
            require(fingerprint == prior["fingerprint"], 409, "FLEET_CONFLICT")
            replayed = True
        else:
            require(can_write, 409, "FLEET_PROTECTED")
            require(board["revision"] == data["revision"], 409, "FLEET_STALE")
            board = deepcopy(board)
            model.act(board, command, actor, stamp)
            model.tick(board, signals, stamp)
            require(board["revision"] > data["revision"], 409, "FLEET_CONFLICT")
            row = dict(id=data["id"], fingerprint=fingerprint, revision=board["revision"])
            _write(repo, {**value, "board": board, "commands": [row, *value["commands"][: RECEIPTS - 1]]})
    return {
        **model.view(board, stamp),
        "warehouse": "WH1",
        "version": VERSION,
        "at": utc(stamp),
        "writable": can_write,
        "simulated": True,
        "production_open": False,
        "field_signed": False,
        "replayed": replayed,
        "feed": feed,
    }

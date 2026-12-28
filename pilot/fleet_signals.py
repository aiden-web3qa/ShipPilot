"""Read the two existing WH1 simulator lanes while the repository holds env.freeze.

Only health flags, counts and the current duty supervisor cross the boundary.
The fleet board never checks devices, issues permits or acknowledges receipts.
"""

import shutil
import sqlite3
from contextlib import closing, contextmanager
from types import SimpleNamespace

from core.common import Problem, now, utc
from edge.capacity import budget
from edge.devices.control import CONFIG
from pilot import accounts, gate, rig, switch_policy, trial, watch

DEVICES = ("top", "side", "scanner", "scale")
FAULTS = {
    "MISSING_MAIN": ("CAMERA", "top"),
    "MISSING_SIDE": ("CAMERA", "side"),
    "CAMERA_ID": ("CAMERA", "top", "side"),
    "FIRST_FRAME_TIMEOUT": ("CAMERA", "top", "side"),
    "ENCODER_FAILED": ("CAMERA", "top", "side"),
    "CODEC": ("CAMERA", "top", "side"),
    "SCANNER": ("SCANNER", "scanner"),
    "SCALE_CALIBRATION": ("SCALE", "scale"),
    "DISK_LOW": ("LOW_DISK",),
    "RECOVERY_REQUIRED": ("PROTECTED",),
}


@contextmanager
def _reader(path):
    uri = path.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as db:
        db.row_factory = sqlite3.Row
        db.execute("pragma query_only=on")
        db.execute("begin")
        yield db


def _roster(env):
    # Accounts.directory() normally also expires idle sessions. Polling a
    # dashboard must not touch or revoke another user's session.
    with _reader(env.accounts.path) as db:
        people = accounts._directory(db)
    stamp = utc(now())
    return {
        r["username"]: r
        for r in people
        if r["enabled"]
        and not r["must_change"]
        and not r["locked_until"]
        and (not r["expires_at"] or r["expires_at"] > stamp)
    }


def _capacity(c, env):
    # Supervisor.storage() can prune preview files above 70%. Use the same
    # headroom calculation without its maintenance or writer connection.
    disk = shutil.disk_usage(env.edge.parent)
    peak = c.execute(
        "select max(n) from (select sum(file_size) n from local_asset group by evidence_id)"
    ).fetchone()[0]
    longest = max(90_000_000, peak or 0)
    space = budget(disk.total, disk.free, longest, 67108864)
    simulated = env.supervisor.simulated_usage
    if simulated is not None and space["action"] != "STOP":
        space = budget(10**10, (100 - simulated) * 10**8, longest, 67108864)
    return space


def _devices(env, station, issues):
    actual = env.supervisor.checks[station]
    if not actual["at"] or actual["epoch"] != env.supervisor.epoch(station):
        raise ValueError("STALE_CHECK")
    ports = actual["ports"]
    devices = {
        role: actual["serials"].get(role) == CONFIG["stations"][station][role]
        and type(ports.get(role)) is int
        and 0 <= ports[role] < len(DEVICES)
        and sum(value == ports[role] for value in ports.values()) == 1
        for role in DEVICES
    }
    for role, ok in devices.items():
        if not ok:
            issues.add("CAMERA" if role in ("top", "side") else role.upper())
    for code in actual["issues"]:
        issue, *affected = FAULTS.get(code, ("DEVICE",))
        issues.add(issue)
        for role in affected:
            devices[role] = False
    if station in env.supervisor.offline:
        issues.add("DEVICE")
    return devices


def _shift(repo, station, roster, issues):
    """Match H08's time window, team, slot and capacity checks without admission."""
    stamp = now()
    board = trial._board(repo)
    if station not in board["controlled"]:
        return None
    row = trial._select(board, station, utc(stamp))
    operator = row["operator"] if row else ""
    try:
        trial._access(row, operator, lambda b: trial._measure(repo, b, roster, stamp, running=True))
    except Problem as exc:
        if exc.code == "TRIAL_UNAVAILABLE":
            raise
        issues.add("PROTECTED" if exc.code == "TRIAL_PROTECTED" else "PAUSED")
    return operator


def _station(repo, station, roster, managers):
    env = repo.env
    issues: set[str] = set()
    switch = repo.data.get("switching", {})
    protected = repo.data.get("protection") or {}
    if (
        station in protected.get("stations", ())
        or getattr(env, "paused", False)
        or switch_policy.isolated(switch)
    ):
        issues.add("PROTECTED")
    if switch_policy.draining(switch) or {"service", station}.intersection(switch.get("paused", ())):
        issues.add("PAUSED")
    operator = _shift(repo, station, roster, issues)
    devices = _devices(env, station, issues)
    with _reader(env.edge) as c:
        duty, _ = watch.load(c, station)
        incident = duty["incident"]
        if incident and incident["kind"] in {"CAMERA", "BACKLOG"}:
            issues.add(incident["kind"])
        pilot = gate.read(c, station)
        if (
            watch.blocked(duty)
            or gate.refusal(pilot, operator or pilot["operator"], env)
            or (getattr(env, "rig_enabled", False) and rig.restricted(env, c, station))
        ):
            issues.add("PAUSED")
        space = _capacity(c, env)
        if space["action"] in ("REQUEST_RELEASE", "STOP"):
            issues.add("LOW_DISK")
        # Use the same receipt verification and quarantine exclusions as
        # shift management. Device state and disk pressure were read above.
        source = SimpleNamespace(
            root=env.root,
            local=env.local,
            keys=env.keys,
            pilot_paused=env.pilot_paused,
            supervisor=SimpleNamespace(problems=lambda _: (), offline=()),
        )
        snap = watch.snapshot(source, c, station)
    if snap["pending"] or snap["discrepancies"]:
        issues.add("BACKLOG")
    owner = duty["owner"]
    return dict(
        owner=owner if owner in managers else next(iter(managers), ""),
        issues=sorted(issues),
        busy=bool(snap["active"] or snap["waiting"]),
        pending=snap["pending"],
        free_mb=int(space["free"] // 1_000_000),
        devices=devices,
    )


def _unavailable(owner=""):
    return dict(
        owner=owner,
        issues=["UNAVAILABLE"],
        busy=False,
        pending=0,
        free_mb=0,
        devices=dict.fromkeys(DEVICES, False),
    )


def collect(repo):
    """Always return both primary stations. Missing observations never mean healthy."""
    try:
        roster = _roster(repo.env)
        # Match identity_policy.sync_owner without rewriting the duty ledger.
        managers = [name for name, row in roster.items() if "manage" in row["permissions"]]
    except Exception:
        return {station: _unavailable() for station in gate.OWNERS}
    result = {}
    for station in gate.OWNERS:
        try:
            result[station] = _station(repo, station, roster, managers)
        except Exception:
            # Do not leak local paths, hardware identifiers or evidence ids.
            result[station] = _unavailable(next(iter(managers), ""))
    return result

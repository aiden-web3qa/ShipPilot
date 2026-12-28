"""H07. Read-only in-flight checks taken under the caller's application write barrier.

Keep opaque per-record identities and content hashes, never raw images, order
numbers, credentials, queue payloads or customer data. A cutover changes only
the selected code. Even an extra business record between checks is unexpected.
"""

import json
import sqlite3
from contextlib import closing, contextmanager
from hashlib import sha256
from zipfile import BadZipFile

import psycopg
from cryptography.exceptions import InvalidSignature
from psycopg import sql

from core.common import Problem, digest, now, require, utc
from pilot.continuity_inventory import KINDS, inventory
from pilot.identity_policy import STATIONS
from pilot.persist_archive import safe
from pilot.persist_check import crosscheck

ACTIVE = ("STARTING", "RECORDING", "CLOSING")
METRICS = ("recording", "sealed", "pending", "unverified", "verified", "quarantined", "waiting")

# Static primary keys. Keep task, attempt, idempotency and delivery history even
# after completion. Do not bind the snapshot to an expiring login or a boot id.
_SERVER = {
    "command_log": "command_id",
    "outbox": "event_id",
    "job": "job_id",
    "chain_head": "chain_id",
    "upload": "upload_id",
    "upload_part": "upload_id number",
    "receipt": "receipt_id",
    "binding_task": "task_id",
    "custody": "local_ticket_id",
    "intake": "intake_id",
    "inspection": "inspect_id",
    "evaluation": "eval_id",
    "case_action": "return_id case_version",
    "assignment": "task_id",
    "delivery": "delivery_id",
    "p2_task": "task_id",
    "p2_delivery": "task_id",
    "p2_attempt": "task_id",
    "p3_timeproof": "request_id",
    "p3_cursor": "shop_id dataset",
}
_LOCAL = {
    "scan_inbox": "scan_id",
    "transfer": "evidence_id",
    "upload_attempt": "upload_id",
    "saved_part": "upload_id part_no",
    "local_command": "command_id",
    "local_result": "command_id",
    "trusted_receipt": "evidence_id",
    "cleanup_intent": "evidence_id batch",
    "released_copy": "evidence_id asset_id",
    "custody_outbox": "ticket",
    "unpack_queue": "seq",
}


def _put(rows, kind, key, body, station=""):
    ident = digest([kind, key])
    group = rows.setdefault(kind, {})
    require(ident not in group, 409, "INTEGRITY")
    group[ident] = dict(sha256=digest(body), station=station if station in STATIONS else "")


def _server(env, rows, counts, blocked):
    with psycopg.connect(env.owner) as c:
        c.execute("set transaction isolation level repeatable read, read only")
        c.execute("set local search_path=ship_p1,pg_catalog")
        c.execute("set local time zone 'UTC'")
        c.execute("select set_config('app.tenant_id','DEMO',true)")
        for table, columns in _SERVER.items():
            # Digest photos and other binary inputs on the database side.
            query = sql.SQL("""select jsonb_build_array({})::text,
                    encode(sha256(convert_to(to_jsonb(t)::text,'UTF8')),'hex')
                    from {} t where tenant_id='DEMO'""").format(
                sql.SQL(",").join(map(sql.Identifier, columns.split())), sql.Identifier(table)
            )
            for key, stamp in c.execute(query):
                _put(rows, table, key, stamp)
        for label, table, where in (
            ("jobs", "job", "state in ('WAIT','RUNNING')"),
            ("running", "job", "state='RUNNING'"),
            ("failed", "job", "state='FAILED'"),
            ("outbox", "outbox", "published_at is null"),
            ("tasks", "p2_task", "status='PENDING'"),
            ("timeproof", "p3_timeproof", "state in ('QUEUED','TSA_PENDING')"),
            ("bindings", "binding_task", "status='PENDING'"),
            ("corrections", "delivery", "correction_due"),
            ("uploads", "upload", "state in ('OPEN','MERGING')"),
            ("unsigned", "receipt", "signed_at is null"),
            ("readers", "read_lease", "closed_at is null and expires_at>now()"),
            ("grants", "access_grant", "revoked_at is null and expires_at>now()"),
            ("audit", "audit_log", "true"),
        ):
            query = sql.SQL("select count(*) from {} where tenant_id='DEMO' and {}").format(
                sql.Identifier(table), sql.SQL(where)
            )
            counts[label] = c.execute(query).fetchall()[0][0]
        if counts["running"]:
            blocked.add("JOB_RUNNING")
        if counts["readers"] or counts["grants"]:
            blocked.add("READER_ACTIVE")
    for name, public in env.keys.items():
        _put(rows, "receipt_keys", name, sha256(public.public_bytes_raw()).hexdigest())
    for name, key in (
        ("audit", env.anchor_sign),
        ("export", env.exports.key),
        ("appeal", env.appeal_key),
        ("receiver", env.receiver_key),
    ):
        _put(rows, "signers", name, sha256(key.public_key().public_bytes_raw()).hexdigest())


@contextmanager
def _read(path):
    safe(path)
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("pragma query_only=on")
        db.execute("begin")
        yield db


def _station(env, sites, rows, counts, blocked):
    with _read(env.edge) as db:
        by_evidence = {r[0]: r[1] for r in db.execute("select evidence_id,station from local_session")}
        for table, columns in _LOCAL.items():
            for row in db.execute("select * from " + table):
                data = dict(row)
                site = data.get("station") or by_evidence.get(data.get("evidence_id"), "")
                _put(rows, table, [data[k] for k in columns.split()], data, site)
                if table == "scan_inbox" and data["state"] == "WAITING":
                    sites[site]["waiting"] += 1
        counts["custody"] = db.execute(
            "select count(*) from custody_outbox where result is null"
        ).fetchone()[0]
        counts["unpack"] = db.execute("select count(*) from unpack_queue where result is null").fetchone()[
            0
        ]
        if db.execute("select 1 from cleanup_intent where state in ('STAGED','CONFIRMED')").fetchone():
            blocked.add("CLEANUP_ACTIVE")
        if db.execute("select 1 from transfer_lease").fetchone():
            blocked.add("TRANSFER_ACTIVE")
        if db.execute("select 1 from local_reader").fetchone():
            blocked.add("READER_ACTIVE")
    with _read(env.root / "appeal.sqlite3") as db:
        counts["permits"] = db.execute(
            "select count(*) from permit where expires>?", (utc(now()),)
        ).fetchone()[0]
        if counts["permits"]:
            blocked.add("READER_ACTIVE")
        for row in db.execute("select * from dossier"):
            status = json.loads(row["body"])["status"]
            counts["uncertain"] += int(status == "UNCERTAIN")
            _put(rows, "appeal", row["id"], dict(row))
        if counts["uncertain"]:
            blocked.add("DELIVERY_UNCERTAIN")
    with _read(env.root / "handoff.sqlite3") as db:
        for row in db.execute("select * from slip"):
            counts["handoffs"] += int(row["state"] == "PENDING")
            _put(rows, "slip", row["id"], dict(row))


def _tally(site, item):
    # Separate network backlog from verification/signature backlog.
    if item["state"] in ACTIVE:
        site["recording"] += 1
    elif item["state"] == "SEALED":
        site["sealed"] += 1
        if item["verified"] and not item["corrupt"]:
            site["verified"] += 1
        elif item["transfer_state"] in ("HASHED", "UPLOADING"):
            site["pending"] += 1
        else:
            site["unverified"] += 1
    elif item["state"] == "QUARANTINED":
        site["quarantined"] += 1


def snapshot(env):
    """Caller owns env.freeze. Never repair, retry, acknowledge or publish here."""
    rows: dict[str, dict] = {}
    counts = dict.fromkeys(
        (
            *KINDS,
            *METRICS,
            "uncertain",
            "handoffs",
            "jobs",
            "running",
            "failed",
            "outbox",
            "tasks",
            "timeproof",
            "bindings",
            "corrections",
            "uploads",
            "unsigned",
            "audit",
            "readers",
            "custody",
            "unpack",
        ),
        0,
    )
    sites: dict[str, dict] = {site: dict(station=site, **dict.fromkeys(METRICS, 0)) for site in STATIONS}
    blocked: set[str] = set()
    try:
        data = inventory(env)
        for kind, group in data.items():
            counts[kind] = len(group)
            for ident, item in group.items():
                station = item["station"]
                _put(rows, kind, ident, item, station)
                if kind == "edge":
                    _tally(sites[station], item)
                    if item["state"] in ACTIVE:
                        # H06 deliberately treats any unfinished recording as
                        # ineligible for backup. It need not be damaged.
                        blocked.add("STATION_BUSY")
                        continue
                if item["corrupt"]:
                    blocked.add("INTEGRITY")
        if any(not j.done() for _, j in list(env.supervisor.jobs.values())):
            blocked.add("STATION_BUSY")
        _station(env, sites, rows, counts, blocked)
        if any(item["waiting"] for item in sites.values()):
            # Restart would cancel waiting scans; resolve them explicitly first.
            blocked.add("SCAN_WAITING")
        _server(env, rows, counts, blocked)
        if "STATION_BUSY" not in blocked:
            # Includes audit/anchor continuity, edge signatures, interrupted
            # captures, handoff chain, signed packages, and retired proof keys.
            crosscheck(env)
    except (InvalidSignature, BadZipFile):
        blocked.add("INTEGRITY")
    except Problem as exc:
        blocked.add("STATION_BUSY" if exc.code == "STATION_BUSY" else "INTEGRITY")
    except (
        OSError,
        sqlite3.Error,
        psycopg.Error,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        RuntimeError,
    ):
        blocked.add("CHECK_FAILED")
    for field in METRICS:
        counts[field] = sum(site[field] for site in sites.values())
    payload = dict(stations=list(sites.values()), counts=counts, rows=rows, blockers=sorted(blocked))
    return dict(**payload, digest=digest(payload))


def review_jobs(env, checkpoint, current):
    """Only new audit anchor jobs are expected after a restrictive action."""
    old = checkpoint["records"].get("job", {})
    live = current["rows"].get("job", {})
    require(all(live.get(k) == v for k, v in old.items()), 409, "SWITCH_CHANGED")
    if old == live:
        return
    with psycopg.connect(env.owner) as c:
        c.execute("set transaction read only")
        c.execute("select set_config('app.tenant_id','DEMO',true)")
        anchors = c.execute(
            """select jsonb_build_array(j.job_id)::text
               from ship_p1.job j join ship_p1.audit_log a
               on a.tenant_id=j.tenant_id and a.chain_id='main'
               and j.business_key='main:' || a.chain_seq::text
               and j.input_ref=jsonb_build_object('chain_id','main','through',a.chain_seq)
               where j.tenant_id='DEMO' and j.kind='ANCHOR'
               and a.chain_seq>%s and a.chain_seq<=%s""",
            (checkpoint["counts"]["audit"], current["counts"]["audit"]),
        )
        allowed = {digest(["job", key]) for (key,) in anchors}
    require(set(live) - set(old) <= allowed, 409, "SWITCH_CHANGED")


def compare(before, after):
    """Return every changed record, keeping aggregate-only changes visible too."""
    result = []
    for kind in sorted(set(before["rows"]) | set(after["rows"])):
        old = before["rows"].get(kind, {})
        new = after["rows"].get(kind, {})
        for key in sorted(set(old) | set(new)):
            if old.get(key) == new.get(key):
                continue
            issue = "MISSING" if key not in new else "EXTRA" if key not in old else "CHANGED"
            result.append(
                dict(kind=kind, id=key, issue=issue, station=(old.get(key) or new[key])["station"])
            )
    if not result and before != after:
        result.append(dict(kind="summary", id="", issue="CHANGED", station=""))
    return result

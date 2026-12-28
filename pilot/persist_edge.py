"""Bind station, appeals and handoffs to a single durable pilot installation."""

import json
import sqlite3
from contextlib import closing
from hashlib import sha256

from core.common import digest, now, require, utc
from core.db import isolated
from edge.db import SQL, check
from edge.manifest import canonical
from edge.runtime import transaction
from edge.seal import fingerprint, resolve
from edge.verify import verify as verify_receipt
from pilot import appeal, endurance, gate, handoff, rig, watch

VERSIONS = {"station": 12, "appeal": 1, "handoff": 1}
LEDGER_VERSION = 1
SCRIPTS = {
    "011.sql": "52dd52d64b83b0b45213790aadf9b2725901c7f86d503d856319ddc0ac08c456",
    "012.sql": "fac52af0d246232d5e0f7533946261f7fdfbc0acdc2ada2e667f36f828908f14",
    "runtime.sql": "9c54a518da6f5db7ff0d97954dcc094e3b0aa012f0d2337f90535493fa97a65f",
    "evidence.sql": "99b6c0c77edbe00b2f2bce9bf5dde47d330fd29d400823c4ef62b1fbbb0f0e98",
}


def _checked_scripts():
    for name, expected in SCRIPTS.items():
        if sha256((SQL / name).read_text("utf8").encode()).hexdigest() != expected:
            raise RuntimeError("EDGE_MIGRATION_CHANGED")
    return SCRIPTS


def _reader_extension(db):
    entry = db.execute("select type from sqlite_schema where name='reader_extension'").fetchone()
    latest = db.execute("select version from release_journal order by revision desc limit 1").fetchone()
    if not entry:
        if latest and latest[0] == "1.2":
            raise RuntimeError("EDGE_READER_MISSING")
        return
    cols = db.execute("pragma table_info(reader_extension)").fetchall()
    if entry[0] != "table" or [(r[1], r[2]) for r in cols] != [("version", "TEXT"), ("checked", "INTEGER")]:
        raise RuntimeError("EDGE_SCHEMA_DRIFT")


def _identity(env, db, name):
    # The optional 1.2 queue reader creates an extension at first activation.
    schema = db.execute(
        """select type,name,sql from sqlite_schema
        where name not glob 'sqlite_*' and not (?='station' and name='reader_extension')
        order by type,name""",
        (name,),
    ).fetchall()
    migrations = {}
    if name == "station":
        _reader_extension(db)
        migrations = _checked_scripts()
    return (
        name,
        LEDGER_VERSION,
        VERSIONS[name],
        digest([tuple(r) for r in schema]),
        digest(migrations),
        appeal.pin(env.durable_key("pilot")),
    )


def _check_store(env, name):
    path = env.root / f"{name}.sqlite3"
    if not path.is_file() or path.is_symlink() or path.is_junction():
        raise RuntimeError("EDGE_DATABASE_MISSING")
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as c:
        c.execute("pragma query_only=on")
        c.execute("begin")
        check(c)
        if c.execute("pragma user_version").fetchone()[0] != VERSIONS[name]:
            raise RuntimeError("EDGE_SCHEMA_VERSION")
        if not c.execute(
            "select 1 from sqlite_schema where type='table' and name='storage_format'"
        ).fetchone():
            raise RuntimeError("EDGE_SCHEMA_MISSING")
        if c.execute("select * from storage_format").fetchall() != [_identity(env, c, name)]:
            raise RuntimeError("EDGE_SCHEMA_DRIFT")
        if name == "station":
            for table in ("station_state", "pilot_state", "rig_state", "shift_watch", "endurance_state"):
                if sorted(r[0] for r in c.execute(f"select station from {table}")) != sorted(gate.OWNERS):
                    raise RuntimeError("EDGE_STATION_MISSING")


def prepare(env):
    """Called before any SQLite CREATE. A lost database must never become an empty desk."""
    _checked_scripts()
    env.edge_ready = False
    env.edge_new = env.durable_key.fresh
    for name in VERSIONS:
        path = env.root / f"{name}.sqlite3"
        if env.edge_new:
            if any(path.with_name(path.name + s).exists() for s in ("", "-wal", "-shm", "-journal")):
                raise RuntimeError("EDGE_DATABASE_EXISTS")
        else:
            _check_store(env, name)


def _register(env, c, name):
    if env.edge_new:
        if name == "station":
            c.execute("""create table interrupted_capture(
                evidence_id text primary key, station text not null, incident text not null,
                boot text not null, recorded text not null)""")
        else:
            c.execute(f"pragma user_version={VERSIONS[name]}")
        c.execute("""create table storage_format(name text primary key, ledger integer not null,
            version integer not null,schema_hash text not null,migrations text not null,
            installation text not null)""")
        c.execute("insert into storage_format values(?,?,?,?,?,?)", _identity(env, c, name))


def _check_station(c, site):
    gate.journal(c, gate.read(c, site))
    _, events = rig.load(c, site)
    for item in events:
        if item["action"] == "CHECK":
            rig.proof(c, site, item["info"])
    _, events, _ = endurance.load(c, site)
    for item in events:
        if item["action"] in endurance.CHECKS:
            endurance.proof(c, item)
    return watch.load(c, site)


def _quarantine_digest(env, c, eid):
    # A half-written movie may have only its .part file (or no bytes at all).
    # Freeze that observed set without treating a recovered frame as an original.
    inventory = []
    for row in c.execute(
        "select asset_id,rel_path from local_asset where tenant='DEMO' and evidence_id=? order by seq",
        (eid,),
    ):
        aid, rel = row
        for suffix in ("", ".part"):
            path = resolve(env.root, rel + suffix)
            inventory.append((aid, rel + suffix, fingerprint(path) if path.exists() else None))
    return digest(inventory)


def _recover_station(env, c, site):
    st, history = _check_station(c, site)
    rig.stop(c, site, "system", "RESTART")
    batch = gate.read(c, site)
    if batch["mode"] != "STOPPED" and (batch["mode"] != "TRAINING" or env.pilot_paused):
        training = batch["mode"] == "TRAINING"
        batch.update(mode="STOPPED", expires_ms=None)
        gate.record(
            c,
            batch,
            "lab-operator" if training else "system",
            "STOP",
            dict(reason="SHOP_PAUSED" if training else "RESTART", resume_training=training),
        )
    incident = st["incident"]
    if incident and (incident["claimed"] or incident["context"] or incident["check"]):
        watch.clear_check(incident)
        incident["claimed"] = None
        watch.record(c, st, history, "system", "RESTART", dict(incident=incident["id"]))
    # A crash between the recorder's quarantine and this transaction must
    # still produce one incident. Preserve evidence without resuming recording.
    isolated = [
        r[0]
        for r in c.execute(
            """select l.evidence_id from local_session l
        left join interrupted_capture i using(evidence_id)
        where l.station=? and l.state='QUARANTINED' and i.evidence_id is null
        order by l.rowid""",
            (site,),
        )
        if r[0] in env.local.isolated
    ]
    if isolated:
        if not incident:
            watch.transition(
                env, c, st, history, dict(action="ALERT", kind="CAMERA", affected=isolated), "system", None
            )
        else:
            incident["affected"] = list(dict.fromkeys(incident["affected"] + isolated))
            incident["times"] += 1
            watch.record(
                c, st, history, "system", "INTERRUPTED", dict(incident=incident["id"], affected=isolated)
            )
        c.executemany(
            "insert into interrupted_capture values(?,?,?,?,?)",
            [(eid, site, st["incident"]["id"], env.boot, utc(now())) for eid in isolated],
        )
        c.executemany(
            "insert into recovery_log values(?,?,?,null,null,'INTERRUPTION_INDEX',?,?)",
            [(env.boot, site, eid, utc(now()), _quarantine_digest(env, c, eid)) for eid in isolated],
        )
    for row in c.execute(
        "select scan_id from scan_inbox where station=? and state='WAITING'", (site,)
    ).fetchall():
        c.execute(
            "insert into recovery_log values(?,?,null,null,null,'WAITING_CANCELLED',?,?)",
            (env.boot, site, utc(now()), row[0]),
        )
    c.execute("update scan_inbox set state='CANCELLED' where station=? and state='WAITING'", (site,))


def activate(env):
    """Run under the station owner lock, before exposing HTTP routes."""
    with isolated(env.dsns["api"], "DEMO", "ship_api") as db:
        row = db.execute("select write_enabled from service_gate where shop_id='SHOP-A'").fetchone()
        require(row, 409, "MISSING_SHOP_GATE")
        env.pilot_paused = not row["write_enabled"]
    with transaction(env.edge) as c:
        _register(env, c, "station")
        c.execute("update station_state set ticket_json=null,config_json='{}'")
        c.execute("delete from pilot_reader where answer is null")
        for site in gate.OWNERS:
            _recover_station(env, c, site)
    with appeal.database(env) as db:
        _register(env, db, "appeal")
        db.execute("delete from permit")
        db.execute("delete from reader where result is null")
        # Finish counting the original ledger before appending restart events.
        for st, events in list(_dossiers(env, db)):
            if st["status"] in ("PENDING", "APPROVED"):
                appeal.invalidate(db, st, events, "system", "RESTORED" if env.restored else "RESTART")
            elif st["status"] in ("SUBMITTED", "UNCERTAIN") and (st["expires_at"] or "") > utc(now()):
                st["expires_at"] = utc(now())
                appeal.save(db, st, events, "system", "EXPIRE", dict(reason="RESTART"))
    with handoff.database(env) as db:
        _register(env, db, "handoff")
        _handoffs(db)
    for name in VERSIONS:
        _check_store(env, name)
    env.edge_ready = True


def _dossiers(env, db):
    events = files = receipts = 0
    for row in db.execute("select id,body from dossier").fetchall():
        st, history = appeal.load(db, dict(id=row["id"], kind=json.loads(row["body"])["kind"]))
        appeal.report(env, st, history)
        events += len(history)
        previous = None
        for event in history:
            info = event["info"]
            if event["action"] == "CORRECT":
                previous = info["withdrawal"]["id"]
            if event["action"] != "BUILD":
                continue
            ref = info["reference"]
            for item in info["files"]:
                appeal.artifact(db, ref, item)
                files += 1
            meta = info["meta"]
            if meta:
                archive = appeal.artifact(
                    db, ref, dict(name="submission.zip", bytes=meta["bytes"], sha256=meta["sha256"])
                )
                require(
                    appeal.pack.verify(archive, appeal.pin(env.appeal_key)) == meta, 409, "PACKAGE_INVALID"
                )
                files += 1
                receipt = db.execute("select packet from receipt where ref=?", (ref,)).fetchone()
                if receipt:
                    appeal.pack.verify_receipt(
                        json.loads(receipt[0]), meta, appeal.pin(env.receiver_key), previous
                    )
                    receipts += 1
                submitted = any(
                    e["action"] == "SUBMIT" and e["info"].get("outcome") in ("RECEIVED", "UNCERTAIN")
                    for e in _until_next_build(history, event["seq"])
                )
                require(bool(receipt) == submitted, 409, "RECEIPT_INVALID")
        yield st, history
    require(
        db.execute("select count(*) from event").fetchone()[0] == events
        and db.execute("select count(*) from artifact").fetchone()[0] == files
        and db.execute("select count(*) from receipt").fetchone()[0] == receipts,
        409,
        "APPEAL_CHAIN",
    )


def _until_next_build(history, start):
    for e in history[start:]:
        if e["action"] == "BUILD":
            break
        yield e


def _handoffs(db):
    total = 0
    for row in db.execute("select * from slip"):
        total += 1
        sid = row["id"]
        first = dict(row)
        first.update(received=None, receiver=None, state="PENDING")
        sha = digest([sid, 1, row["actor"], None, first])
        expected = [(1, row["actor"], sha)]
        if row["state"] != "PENDING":
            require(
                row["state"] in ("RECEIVED", "OUTDATED") and row["received"] and row["receiver"],
                409,
                "SLIP_STATE",
            )
            expected.append((2, row["receiver"], digest([sid, 2, row["receiver"], sha, dict(row)])))
        else:
            require(not row["received"] and not row["receiver"], 409, "SLIP_STATE")
        actual = db.execute("select seq,actor,sha from slip_history where id=? order by seq", (sid,))
        require(expected == [tuple(r) for r in actual], 409, "SLIP_CHAIN")
    return total


def _verify_sealed(env, c, row):
    eid = row["evidence_id"]
    meta = json.loads(row["data"])
    manifest = json.loads(row["body"])
    require(
        canonical(manifest) == row["body"]
        and digest(manifest) == row["sha256"] == row["manifest_sha256"]
        and manifest["evidence_id"] == eid
        and manifest["station_id"] == row["station"]
        and manifest["session_id"] == row["session_id"]
        and manifest["shift_ticket_id"] == row["ticket"]
        and manifest["operator_id"] == meta["actor"]
        and manifest["recorded_at"] == meta["recorded_at"]
        and all(
            manifest[k] == meta["scan"][k]
            for k in ("purpose", "scan_value", "local_ticket_id", "unreadable_reason")
        )
        and manifest["config_sha256"] == meta["config"]
        and manifest["boot_id"] == row["boot_id"],
        409,
        "EDGE_MANIFEST",
    )
    assets = c.execute(
        """select a.*,r.bytes released from local_asset a
        left join released_copy r using(tenant,evidence_id,asset_id)
        where a.tenant='DEMO' and a.evidence_id=? order by seq""",
        (eid,),
    ).fetchall()
    require(len(assets) == len(manifest["assets"]), 409, "EDGE_ASSETS")
    for item, entry in zip(assets, manifest["assets"], strict=True):
        require(
            item["state"] == "HASHED"
            and item["seq"] == entry["seq"]
            and item["asset_id"] == entry["asset_id"]
            and item["file_size"] == entry["bytes"]
            and item["sha256"] == entry["sha256"],
            409,
            "EDGE_ASSET_METADATA",
        )
        path = resolve(env.root, item["rel_path"])
        if row["transfer_state"] == "VERIFIED" and item["released"] == entry["bytes"] and not path.exists():
            require(
                c.execute(
                    """select 1 from released_copy r join cleanup_intent i using(tenant,evidence_id,batch)
                    where r.tenant='DEMO' and r.evidence_id=? and r.asset_id=? and i.state='FINISHED'""",
                    (eid, entry["asset_id"]),
                ).fetchone(),
                409,
                "EDGE_RELEASE",
            )
            continue
        require(
            path.is_file() and fingerprint(path) == (entry["bytes"], entry["sha256"]),
            409,
            "EDGE_ASSET_DAMAGED",
        )
    if row["transfer_state"] == "VERIFIED":
        require(row["packet"], 409, "EDGE_RECEIPT_MISSING")
        packet = json.loads(row["packet"])
        require(packet["body"]["receipt_id"] == row["receipt_ref"], 409, "EDGE_RECEIPT_TARGET")
        verify_receipt(packet, manifest, "DEMO", json.loads(row["objects"]), env.keys)
        return True
    require(
        row["transfer_state"] in ("HASHED", "UPLOADING", "VERIFYING", "SIGN_PENDING")
        and not row["packet"]
        and not row["receipt_ref"],
        409,
        "EDGE_TRANSFER",
    )
    return False


def verify(env) -> dict:
    """Integrity check for an idle snapshot. Intentionally performs no repairs."""
    for name in VERSIONS:
        _check_store(env, name)
    with transaction(env.edge) as c:
        require(
            not c.execute(
                "select 1 from local_session where tenant<>'DEMO' or station not in ('ST-03','RC-02')"
            ).fetchone(),
            409,
            "EDGE_SCOPE",
        )
        incidents = 0
        for site in gate.OWNERS:
            state, _ = _check_station(c, site)
            incidents += int(bool(state["incident"]))
        sealed = verified = quarantined = 0
        for row in c.execute("""select l.*,s.data,m.body,m.sha256,t.state transfer_state,
            t.manifest_sha256,t.receipt_ref,r.packet,r.objects from local_session l
            left join session_meta s using(tenant,session_id)
            left join sealed_manifest m using(tenant,evidence_id)
            left join transfer t using(tenant,evidence_id)
            left join trusted_receipt r using(tenant,evidence_id)
            where l.tenant='DEMO'"""):
            require(row["state"] not in ("STARTING", "RECORDING", "CLOSING"), 409, "STATION_BUSY")
            if row["state"] == "SEALED":
                require(row["body"] and row["data"], 409, "EDGE_MANIFEST_MISSING")
                sealed += 1
                verified += int(_verify_sealed(env, c, row))
            else:
                require(not row["body"] and not row["transfer_state"], 409, "EDGE_SEALED_CONFLICT")
                if row["state"] == "QUARANTINED":
                    ledger = c.execute(
                        """select derived from interrupted_capture join recovery_log
                            using(boot,station,evidence_id)
                            where evidence_id=? and station=? and reason='INTERRUPTION_INDEX'""",
                        (row["evidence_id"], row["station"]),
                    ).fetchall()
                    require(
                        len(ledger) == 1 and ledger[0][0] == _quarantine_digest(env, c, row["evidence_id"]),
                        409,
                        "EDGE_QUARANTINE",
                    )
                    quarantined += 1
        require(
            c.execute("select count(*) from interrupted_capture").fetchone()[0] == quarantined,
            409,
            "EDGE_QUARANTINE",
        )
        waiting = c.execute("select count(*) from scan_inbox where state='WAITING'").fetchone()[0]
    with appeal.database(env) as db:
        appeals = sum(1 for _ in _dossiers(env, db))
    with handoff.database(env) as db:
        handoffs = _handoffs(db)
    return dict(
        version=VERSIONS["station"],
        ledger=LEDGER_VERSION,
        sealed=sealed,
        verified=verified,
        pending=sealed - verified,
        quarantined=quarantined,
        waiting=waiting,
        handoffs=handoffs,
        appeals=appeals,
        incidents=incidents,
    )

"""SQLite consistency checks, credential invalidation and staged hub cutover."""

import sqlite3
import ssl
from contextlib import closing, contextmanager
from hashlib import sha256

from core.common import now, require
from pilot import net_hub as hub
from pilot import net_wire as wire
from pilot import persist_archive as ar

TABLES = {
    "hub_meta",
    "hub_bind",
    "hub_log",
    "hub_clip",
    "hub_media",
    "net_lane",
    "net_binding",
    "net_log",
    "net_command",
    "net_job",
    "net_upload",
    "net_alert",
}
RECOVERY = """create table if not exists dr_recovery(
    archive text primary key, source text not null, destination text not null,
    restored integer not null, activated integer not null default 0,
    operator text not null default '', reason text not null default '')"""


@contextmanager
def database(path, write=False):
    wire.private_path(path)
    hub._check_sidecars(path)
    uri = path.as_uri() + ("?mode=rw" if write else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=4, isolation_level=None)) as c:
        c.row_factory = sqlite3.Row
        c.execute("pragma trusted_schema=off")
        c.execute("pragma foreign_keys=on")
        if write:
            c.execute("pragma synchronous=full")
            c.execute("pragma journal_mode=wal")
            c.execute("begin immediate")
        else:
            c.execute("begin")
        try:
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise


def valid(ok):
    require(ok, 409, "DR_DATABASE")


def _schema(c, allow_pending):
    tables = {r[0] for r in c.execute("select name from sqlite_schema where type='table'")}
    from pilot.unified_hub import TABLES as originals

    valid((tables - {"dr_recovery"}) in (TABLES, TABLES | originals))
    valid(
        not c.execute("""select 1 from sqlite_schema where type not in ('table','index')
                              or lower(sql) like '%virtual table%'""").fetchone()
    )
    indexes = {r[0] for r in c.execute("select name from sqlite_schema where type='index'")}
    valid({"net_one_job", "net_recent", "net_open", "hub_clip_job"} <= indexes)
    valid([r[0] for r in c.execute("pragma integrity_check")] == ["ok"])
    valid(not c.execute("pragma foreign_key_check").fetchone())
    if "dr_recovery" in tables:
        rows = c.execute("select * from dr_recovery order by rowid desc").fetchall()
        valid(rows and all(row["activated"] > 0 for row in rows[1:]))
        valid(allow_pending or rows[0]["activated"] > 0)
    meta = c.execute("select * from hub_meta").fetchall()
    valid(len(meta) == 1 and meta[0]["version"] == wire.VERSION and wire.hexkey(meta[0]["fingerprint"]))
    return meta[0]["fingerprint"]


def _bindings(c):
    lanes = {row["station"]: row for row in c.execute("select * from net_lane")}
    valid(set(lanes) == set(wire.STATIONS))
    bound = {}
    for row in c.execute("select * from hub_bind"):
        device, station = row["device"], row["station"]
        valid(station in lanes and lanes[station]["device"] == device)
        if device is None:
            valid(wire.hexkey(row["ticket"]) and row["secret"] is None)
        else:
            valid(wire.hexkey(device, 32) and wire.hexkey(row["secret"]))
            valid(
                c.execute(
                    "select 1 from net_binding where device=? and station=?", (device, station)
                ).fetchone()
            )
            bound[station] = device
    valid(bound == {k: v["device"] for k, v in lanes.items() if v["device"] is not None})
    return bound


def _media(c):
    # Unfinished chunks are evidence of interrupted work, never a completed receipt.
    clips = c.execute("""select h.*, j.stage, j.device as owner, m.event as final_event
                from hub_clip h join net_job j on h.job=j.id left join hub_media m on m.job=j.id""")
    for row in clips:
        size, raw = row["size"], row["raw"]
        valid(type(size) is int and isinstance(raw, bytes) and 0 < len(raw) <= size <= hub.media.LIMIT)
        valid(wire.hexkey(row["event"], 32) and row["view"] in hub.media.VIEWS and wire.hexkey(row["sha"]))
        valid(row["device"] == row["owner"] and row["stage"] in {"DONE", "CAPTURING", "HOLD"})
        if row["stage"] == "DONE":
            valid(len(raw) == size and row["event"] == row["final_event"])
        if len(raw) == size:
            valid(raw[4:8] == b"ftyp" and sha256(raw).hexdigest() == row["sha"])
        else:
            valid(len(raw) % hub.media.BLOCK == 0)
    valid(not c.execute("select 1 from hub_clip group by job having count(distinct event)>1").fetchone())


def inspect(c, *, allow_pending=False):
    pin = _schema(c, allow_pending)
    bound = _bindings(c)
    _media(c)
    receipts = pending = 0
    for job in c.execute("select * from net_job"):
        valid(wire.hexkey(job["id"], 32) and hub.store.PARCEL.fullmatch(job["parcel"]))
        if job["stage"] == "DONE":
            proof = hub.verify(c, job["receipt"])
            valid(proof["parcel"] == job["parcel"] and proof["station"] == job["station"])
            receipts += 1
        else:
            valid(job["receipt"] is None and job["media"] is None)
            if job["stage"] in {"LEASED", "CAPTURING"}:
                valid(job["device"] and bound.get(job["station"]) == job["device"])
            pending += 1
    valid(c.execute("select count(*) from hub_media").fetchone()[0] == receipts)
    valid(
        c.execute("select count(*) from net_upload where op='finish' or receipt is not null").fetchone()[0]
        == receipts
    )
    from pilot.unified_hub import audit

    for committed, _, _ in audit(c):
        if committed:
            receipts += 1
        else:
            pending += 1
    return dict(
        fingerprint=pin,
        receipts=receipts,
        pending=pending,
        revision=c.execute("select coalesce(max(revision),0) from net_log").fetchone()[0],
    )


def invalidate(c, archive_id, old_pin, pin):
    stamp = hub.seconds()
    c.execute(RECOVERY)
    c.execute(
        "insert into dr_recovery(archive,source,destination,restored) values(?,?,?,?)",
        (archive_id, old_pin, pin, stamp),
    )
    for row in c.execute("select * from hub_bind").fetchall():
        if row["device"]:
            hub.store.revoke(c, row["station"], stamp)
        c.execute(
            "insert into hub_log values(?,?,?,?)",
            (stamp, "restore-revoke", row["station"], row["device"] or "PENDING"),
        )
    c.execute("delete from hub_bind")
    # A queued item may have been leased on the lost machine after the snapshot.
    # RELEASED jobs stay suspended and already require explicit resumption.
    for job in c.execute("select * from net_job where stage='QUEUED'").fetchall():
        rev = c.execute(
            "insert into net_log(at,actor,station,action,detail) values(?,?,?,?,?)",
            (stamp, "system", job["station"], "restore-hold", job["parcel"]),
        ).lastrowid
        c.execute("update net_job set stage='HOLD', at=?,revision=? where id=?", (stamp, rev, job["id"]))
    c.execute("update hub_meta set fingerprint=?", (pin,))
    c.execute("insert into hub_log values(?,?,?,?)", (stamp, "restore", "WH1", archive_id))
    valid(not c.execute("select 1 from net_job where stage not in ('DONE','HOLD','RELEASED')").fetchone())


def certificate(home):
    cfg = hub.profile(home)
    path = wire.private_path(home / "server.pem")
    key = wire.private_path(home / "server.key")
    valid(path.read_bytes() == cfg["certificate"].encode("ascii"))
    cert = hub.x509.load_pem_x509_certificate(path.read_bytes())
    valid(cert.not_valid_before_utc <= now() < cert.not_valid_after_utc)
    names = cert.extensions.get_extension_for_class(hub.x509.SubjectAlternativeName)
    valid(names.value.get_values_for_type(hub.x509.IPAddress) == [wire.address(cfg["host"], cfg["port"])])
    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(path, key)
    return cfg


def prepare(home, info, host, port):
    key, cert, pin = hub.create_cert(wire.address(host, port))
    cfg = dict(
        host=host,
        port=port,
        certificate=cert.decode("ascii"),
        fingerprint=pin,
        version=wire.VERSION,
        warehouse="WH1",
    )
    ar.atomic(home / "server.key", key)
    ar.atomic(home / "server.pem", cert)
    ar.atomic(home / "endpoint.json", ar.encode(cfg))
    certificate(home)
    with database(home / hub.DB, write=True) as c:
        invalidate(c, info["id"], info["fingerprint"], pin)
        result = inspect(c, allow_pending=True)
        valid(result["fingerprint"] == pin and pin != info["fingerprint"])
        valid(all(result[k] == info[k] for k in ("receipts", "pending")))
    return result

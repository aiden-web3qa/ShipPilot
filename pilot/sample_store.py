"""Sample storage is included in the same checked PostgreSQL snapshots as the order evidence."""

import hashlib
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from core.common import digest, require, utc, now
from core.db import ROOT
from pilot import trade_schema

TABLES = ("sample_config", "sample_item", "sample_event")
SCRIPT = "75f2187fd944ba771689b5901a7e0b9a0a965679f9bfafa6c9122115b5be70fe"
COLS = "sid,stamp,kind,stage,cohort,partition_name,permit,cloud,fingerprint,state,votes,truth,result,revision"


def exists(c):
    return c.execute("select to_regnamespace('ship_samples') is not null").fetchone()[0]


def create(c, *, blank=False):
    sql = (ROOT / "db/samples/001.sql").read_text("utf-8")
    if hashlib.sha256(sql.encode()).hexdigest() != SCRIPT:
        raise RuntimeError("SAMPLE_MIGRATION")
    c.execute(sql)
    if not blank:
        c.execute(
            "insert into ship_samples.sample_config values(1,%s,%s)",
            (SCRIPT, trade_schema.layout(c, "ship_samples")),
        )


def prepare(c):
    c.execute("set local lock_timeout='4s'")
    c.execute("select pg_advisory_xact_lock(718031)")
    if not exists(c):
        create(c)


def get(c, sid, locked=False):
    with c.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            "select "
            + COLS
            + ",photo from ship_samples.sample_item where sid=%s"
            + (" for update" if locked else ""),
            (sid,),
        ).fetchone()
    require(row is not None, 404, "SAMPLE_UNKNOWN")
    if row["photo"] is not None:
        require(hashlib.sha256(row["photo"]).hexdigest() == row["fingerprint"], 409, "SAMPLE_INTEGRITY")
    return row


def append(c, item, actor, action, command, request):
    sid = item["sid"]
    item["revision"] += 1
    seq = item["revision"]
    values = {
        k: Jsonb(v) if k in {"votes", "truth", "result"} and v is not None else v for k, v in item.items()
    }
    parent = ""
    if seq == 1:
        c.execute(
            """insert into ship_samples.sample_item
        (sid,stamp,kind,stage,cohort,partition_name,permit,cloud,fingerprint,photo,state,votes,truth,result,revision)
        values(%(sid)s,%(stamp)s,%(kind)s,%(stage)s,%(cohort)s,%(partition_name)s,%(permit)s,%(cloud)s,
               %(fingerprint)s,%(photo)s,%(state)s,%(votes)s,%(truth)s,%(result)s,%(revision)s)""",
            values,
        )
    else:
        previous = c.execute(
            "select checksum from ship_samples.sample_event where sid=%s and seq=%s", (sid, seq - 1)
        ).fetchone()
        require(previous, 409, "SAMPLE_INTEGRITY")
        parent = previous[0]
        cur = c.execute(
            """update ship_samples.sample_item set state=%(state)s,votes=%(votes)s,truth=%(truth)s,
            result=%(result)s,revision=%(revision)s,photo=%(photo)s where sid=%(sid)s and revision=%(revision)s-1""",
            values,
        )
        require(cur.rowcount == 1, 409, "SAMPLE_STALE")
    event = dict(
        sid=sid,
        seq=seq,
        command=command,
        actor=actor,
        action=action,
        stamp=utc(now()),
        request=request,
        parent=parent,
        snapshot=digest({k: v for k, v in item.items() if k != "photo"}),
    )
    event["checksum"] = digest(event)
    c.execute(
        """insert into ship_samples.sample_event values(%(sid)s,%(seq)s,%(command)s,%(actor)s,
                   %(action)s,%(stamp)s,%(request)s,%(parent)s,%(snapshot)s,%(checksum)s)""",
        event,
    )


def reconcile(c):
    config = c.execute("select * from ship_samples.sample_config").fetchall()
    if config != [(1, SCRIPT, trade_schema.layout(c, "ship_samples"))]:
        raise RuntimeError("SAMPLE_SCHEMA")
    if c.execute("""select cohort from ship_samples.sample_item group by cohort
        having count(distinct (kind,partition_name))>1 limit 1""").fetchone():
        raise RuntimeError("SAMPLE_SPLIT")
    with c.cursor(row_factory=dict_row) as cur:
        cur.execute("select * from ship_samples.sample_event order by sid,seq")
        heads = {}
        for e in cur:
            seq, prev, _ = heads.get(e["sid"], (0, "", None))
            saved = e.pop("checksum")
            if e["seq"] != seq + 1 or e["parent"] != prev or saved != digest(e):
                raise RuntimeError("SAMPLE_HISTORY")
            heads[e["sid"]] = (seq + 1, saved, e["snapshot"])
    with c.cursor(name="sample_validation", row_factory=dict_row) as cur:
        cur.itersize = 12
        cur.execute("select " + COLS + ",photo from ship_samples.sample_item")
        for row in cur:
            photo = row.pop("photo")
            if photo is not None and hashlib.sha256(photo).hexdigest() != row["fingerprint"]:
                raise RuntimeError("SAMPLE_MEDIA")
            seq, _, snap = heads.pop(row["sid"], (0, None, None))
            if seq != row["revision"] or digest(row) != snap:
                raise RuntimeError("SAMPLE_RECONCILE")
    if heads:
        raise RuntimeError("SAMPLE_HISTORY")

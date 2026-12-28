import json
import sqlite3
from contextlib import contextmanager

from core.common import now, require, utc
from edge.db import connect
from edge.media.capture import tick


@contextmanager
def transaction(path):
    with connect(path) as c:
        c.row_factory = sqlite3.Row
        c.execute("BEGIN IMMEDIATE")
        yield c


def load(c, sid, tenant="DEMO"):
    row = c.execute(
        "select l.*,m.data from local_session l join session_meta m using(tenant,session_id) where l.tenant=? and l.session_id=?",
        (tenant, sid),
    ).fetchone()
    require(row, 404, "SESSION_NOT_VISIBLE")
    return dict(row), json.loads(row["data"])


def store(c, row, d):
    c.execute(
        "update session_meta set data=? where tenant=? and session_id=?",
        (json.dumps(d), row["tenant"], row["session_id"]),
    )


def event(c, row, kind, data, at=None):
    ids = (row["tenant"], row["session_id"])
    seq = c.execute(
        "select coalesce(max(seq),0)+1 from event_log where tenant=? and session_id=?", ids
    ).fetchone()[0]
    c.execute(
        "insert into event_log values(?,?,?,?,?,?,?,?)",
        (*ids, seq, row["boot_id"], tick() if at is None else at, utc(now()), kind, json.dumps(data)),
    )
    return seq


def bump(c, row, state):
    changed = c.execute(
        """update local_session set state=?,revision=revision+1 where tenant=? and session_id=?
      and revision=? and controller_epoch=? and state=?""",
        (state, row["tenant"], row["session_id"], row["revision"], row["controller_epoch"], row["state"]),
    )
    require(changed.rowcount == 1, 409, "SESSION_CHANGED")
    row["state"] = state
    row["revision"] += 1
    if state in ("ABORTED", "QUARANTINED", "SEALED"):
        c.execute(
            "update station_state set revision=revision+1 where tenant=? and station=?",
            (row["tenant"], row["station"]),
        )

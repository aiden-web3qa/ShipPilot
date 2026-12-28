"""Immutable, per-order evidence events. A sealed copy travels with the business backup."""

import hashlib
from uuid import UUID

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from core.common import digest, now, require, utc
from core.db import ROOT
from pilot import trade_schema

TABLES = ("dossier_config", "dossier_event", "dossier_file")
SCRIPT = "38b000310630e4c62777be8fb64c360480640811553c6a9c57048d0e59acd3a0"


def exists(c):
    return c.execute("select to_regnamespace('ship_dossier') is not null").fetchone()[0]


def create(c, *, blank=False):
    text = (ROOT / "db/dossier/001.sql").read_text("utf8")
    if hashlib.sha256(text.encode()).hexdigest() != SCRIPT:
        raise RuntimeError("DOSSIER_MIGRATION_CHANGED")
    c.execute(text)
    if not blank:
        c.execute(
            "insert into ship_dossier.dossier_config values (1,%s,%s)",
            (SCRIPT, trade_schema.layout(c, "ship_dossier")),
        )


def one(ok):
    require(ok, 409, "DOSSIER_INTEGRITY")


def files(c, key):
    return dict(
        c.execute("select name,value from ship_dossier.dossier_file where command=%s", (key,)).fetchall()
    )


def inventory(items):
    return [
        dict(name=k, bytes=len(v), sha256=hashlib.sha256(v).hexdigest()) for k, v in sorted(items.items())
    ]


def checked_files(c, event):
    items = files(c, event["command"])
    one(inventory(items) == event["body"].get("files", []))
    if event["action"] == "seal":
        from pilot import unified_proof

        fields = event["body"]
        meta = {k: fields[k] for k in unified_proof.META}
        index = unified_proof.index(meta, fields["files"])
        unified_proof.verify(meta, index, items.__getitem__)
    elif event["action"] == "export":
        from core.common import Problem
        from pilot.dossier_pack import verify

        try:
            raw = items["dossier.zip"]
            body = event["body"]
            one(hashlib.sha256(raw).hexdigest() == body["sha256"])
            manifest = verify(raw, body["pin"])
            one(all(manifest[k] == event[k] for k in ("source", "oid", "cid")))
            one(manifest["approved"] == body["approval"])
        except Exception as exc:
            raise Problem(409, "DOSSIER_INTEGRITY") from exc
    return items


def history(c, source, oid, deep=False):
    if not exists(c):
        return []
    with c.cursor(row_factory=dict_row) as cur:
        records = cur.execute(
            """select * from ship_dossier.dossier_event
            where source=%s and oid=%s order by version""",
            (source, oid),
        ).fetchall()
    prev = ""
    approvals = {}
    for i, e in enumerate(records, 1):
        e.update(at=utc(e["at"]), command=str(e["command"]))
        checksum = e.pop("checksum")
        one(e["parent"] == prev and e["version"] == i and digest(e) == checksum)
        e["checksum"] = prev = checksum
        if e["action"] == "approve":
            approvals[e["cid"]] = checksum
        elif e["action"] == "export":
            one(e["cid"] in approvals and approvals[e["cid"]] == e["body"].get("approval"))
        elif e["cid"]:
            approvals.pop(e["cid"], None)
        else:
            approvals.clear()
        if deep:
            checked_files(c, e)
    return records


def append(c, scope, events, cmd, request_hash, actor, op, cid, body, items):
    entry = dict(
        source=scope[0],
        oid=scope[1],
        version=len(events) + 1,
        cid=cid,
        command=cmd,
        actor=actor,
        action=op,
        at=utc(now()),
        request_hash=request_hash,
        body=body,
        parent=events[-1]["checksum"] if events else "",
    )
    entry["checksum"] = digest(entry)
    c.execute(
        """insert into ship_dossier.dossier_event
       (source,oid,version,cid,command,actor,action,at,request_hash,body,parent,checksum)
       values (%(source)s,%(oid)s,%(version)s,%(cid)s,%(command)s,%(actor)s,%(action)s,
       %(at)s,%(request_hash)s,%(body)s,%(parent)s,%(checksum)s)""",
        {**entry, "body": Jsonb(body)},
    )
    for name, raw in items.items():
        c.execute("insert into ship_dossier.dossier_file values (%s,%s,%s)", (UUID(cmd), name, raw))
    return entry


def reconcile(c):
    try:
        row = c.execute("select * from ship_dossier.dossier_config").fetchall()
        one(row == [(1, SCRIPT, trade_schema.layout(c, "ship_dossier"))])
        for source, oid in c.execute(
            "select distinct source,oid from ship_dossier.dossier_event"
        ).fetchall():
            if source == "SIM":
                one(c.execute("select 1 from ship_trade.trade_order where id=%s", (int(oid),)).fetchone())
            else:
                one(
                    c.execute(
                        """select 1 from ship_p1.sale_order where tenant_id='DEMO'
                      and shop_id='SHOP-A' and order_id=%s""",
                        (oid,),
                    ).fetchone()
                )
            history(c, source, oid, True)
    except Exception as exc:
        raise RuntimeError("DOSSIER_RECONCILE") from exc

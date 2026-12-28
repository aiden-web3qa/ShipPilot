"""Resumable transfer of two short synthetic MP4 samples per WH1 finish event.

The service only persists bounded opaque bytes. It never opens a client-supplied
path or runs a video decoder in the listening process.
"""

import base64
import binascii
import sqlite3
from contextlib import closing
from hashlib import sha256

from cryptography.exceptions import InvalidTag

from core.common import Problem, digest, require
from pilot import net_wire as wire
from pilot.persist_archive import seal, unseal

VIEWS = ("top", "side")
LIMIT = 256 * 1024
BLOCK = 9216


def init(c):
    c.execute("""create table hub_clip(job text not null references net_job(id),device text not null,
                 event text not null,view text not null,size integer not null,sha text not null,
                 raw blob not null,primary key(event,view))""")
    c.execute("create index hub_clip_job on hub_clip(job,device)")
    c.execute("""create table hub_media(job text primary key references net_job(id),
              event text unique not null,manifest text not null)""")


def capture(db, key, item):
    from pilot.net_sample import clips

    packet = item["sample"]
    pair = clips(packet["station"], packet["parcel"], packet["job"], packet["at"])
    require(set(pair) == set(VIEWS), 409, "NET_MEDIA")
    for view, raw in pair.items():
        require(0 < len(raw) <= LIMIT, 409, "NET_MEDIA")
        ref = item["event"]["id"] + "/" + view
        db.execute("insert into local_clip values(?,?)", (ref, seal(key, "clip/" + ref, raw)))


def _source(home, ev):
    key = wire.private_path(home / "node.key").read_bytes()
    path = wire.private_path(home / "node.sqlite3")
    result = {}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        for view in VIEWS:
            ref = ev + "/" + view
            row = db.execute("select raw from local_clip where ref=?", (ref,)).fetchone()
            require(row, 409, "NET_MEDIA")
            try:
                result[view] = unseal(key, "clip/" + ref, row[0])
            except (InvalidTag, ValueError) as exc:
                raise Problem(409, "NET_MEDIA") from exc
    return result


def send(home, row, pair, event):
    for view, raw in _source(home, event["id"]).items():
        info = dict(
            view=view, event=event["id"], job=event["job"], size=len(raw), sha=sha256(raw).hexdigest()
        )
        pos = 0
        query = True
        while query or pos < len(raw):
            part = b"" if query else raw[pos : pos + BLOCK]
            payload = dict(**info, offset=pos, chunk=base64.b64encode(part).decode("ascii"))
            response = wire._call(row, "/v1/block", row["token"], dict(**pair, data=payload))
            cursor = response.get("offset")
            require(
                type(cursor) is int
                and 0 <= cursor <= len(raw)
                and (query or cursor == pos + len(part))
                and response == dict(**info, offset=cursor),
                502,
                "NET_RESPONSE",
            )
            query = False
            pos = cursor


def append(c, station, device, data):
    require(
        isinstance(data, dict)
        and set(data) == {"job", "event", "view", "offset", "size", "sha", "chunk"}
        and wire.hexkey(data["job"], 32)
        and wire.hexkey(data["event"], 32)
        and wire.hexkey(data["sha"])
        and data["view"] in VIEWS
        and type(data["size"]) is int
        and type(data["offset"]) is int
        and 0 <= data["offset"] <= data["size"] <= LIMIT
        and data["size"] >= 32
        and isinstance(data["chunk"], str)
        and len(data["chunk"]) <= BLOCK * 4 // 3,
        422,
        "FIELDS",
    )
    event, view, job = data["event"], data["view"], data["job"]
    try:
        part = base64.b64decode(data["chunk"], validate=True)
    except (binascii.Error, ValueError) as exc:
        raise Problem(422, "FIELDS") from exc
    at = data["offset"]
    require(not part and at == 0 or part and len(part) == min(BLOCK, data["size"] - at), 422, "NET_SIZE")
    task = c.execute(
        "select stage from net_job where id=? and station=? and device=?", (job, station, device)
    ).fetchone()
    require(task and task["stage"] in ("CAPTURING", "DONE"), 409, "NET_STAGE")
    prev = c.execute("select * from hub_clip where event=? and view=?", (event, view)).fetchone()
    info = {k: data[k] for k in ("job", "event", "view", "size", "sha")}
    if prev:
        require(
            prev["job"] == job
            and prev["device"] == device
            and prev["size"] == data["size"]
            and prev["sha"] == data["sha"],
            409,
            "NET_MEDIA",
        )
    raw = prev["raw"] if prev else b""
    if task["stage"] == "DONE":
        require(
            prev
            and not part
            and c.execute("select 1 from hub_media where job=? and event=?", (job, event)).fetchone(),
            409,
            "NET_STAGE",
        )
    else:
        # At most one unfinished pair per grant, even with a failing uploader.
        require(
            not c.execute("select 1 from hub_clip where job=? and event<>?", (job, event)).fetchone(),
            409,
            "NET_MEDIA",
        )
    if part:
        require(at == len(raw), 409, "NET_OFFSET")
        raw += part
        if len(raw) == data["size"]:
            require(sha256(raw).hexdigest() == data["sha"] and raw[4:8] == b"ftyp", 409, "NET_MEDIA")
        c.execute(
            "insert or replace into hub_clip values(?,?,?,?,?,?,?)",
            (job, device, event, view, data["size"], data["sha"], raw),
        )
    return dict(**info, offset=len(raw))


def manifest(c, job, device, event):
    rows = c.execute("select * from hub_clip where job=? and device=? and event=?", (job, device, event))
    info = {}
    for row in rows:
        raw = row["raw"]
        require(len(raw) == row["size"] and sha256(raw).hexdigest() == row["sha"], 409, "NET_MEDIA")
        info[row["view"]] = {"sha256": row["sha"], "bytes": row["size"]}
    require(set(info) == set(VIEWS) and info["top"]["sha256"] != info["side"]["sha256"], 409, "NET_MEDIA")
    return info


def commit(c, device, event):
    job, op = event["job"], event["op"]
    if op == "finish":
        pin = digest(manifest(c, job, device, event["id"]))
        c.execute(
            "update net_job set media=? where id=? and device=? and media is null", (pin, job, device)
        )
        require(
            c.execute(
                "select 1 from net_job where id=? and device=? and media=?", (job, device, pin)
            ).fetchone(),
            409,
            "NET_MEDIA",
        )
        c.execute("insert or ignore into hub_media values(?,?,?)", (job, event["id"], pin))
        require(
            c.execute(
                "select 1 from hub_media where job=? and event=? and manifest=?", (job, event["id"], pin)
            ).fetchone(),
            409,
            "NET_MEDIA",
        )


def clear(c, job, device=None):
    c.execute(
        """delete from hub_clip where job=? and (? is null or device=?)
               and not exists(select 1 from hub_media where job=?)""",
        (job, device, device, job),
    )


def check(c, result):
    row = c.execute(
        """select j.id,j.device,u.id as event,m.manifest,j.media from net_job j
                   join net_upload u on u.job=j.id and u.receipt=j.receipt
                   join hub_media m on m.job=j.id and m.event=u.id where j.receipt=?""",
        (result["receipt"],),
    ).fetchone()
    require(row, 409, "NET_MEDIA")
    info = manifest(c, row["id"], row["device"], row["event"])
    require(digest(info) == row["manifest"] == row["media"], 409, "NET_MEDIA")
    return dict(result, media=info)


def export(c, result, out):
    wire.private_path(out)
    require(not out.exists() and out.parent.is_dir(), 409, "NET_DIRECTORY")
    rows = c.execute(
        """select view,raw from hub_clip join net_job on net_job.id=hub_clip.job
                      where receipt=?""",
        (result["receipt"],),
    ).fetchall()
    require(len(rows) == 2 and {r["view"] for r in rows} == set(VIEWS), 409, "NET_MEDIA")
    out.mkdir()
    for row in rows:
        with (out / (row["view"] + ".mp4")).open("xb") as stream:
            stream.write(row["raw"])

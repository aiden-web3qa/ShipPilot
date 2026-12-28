"""Resumable ST-03 / RC-02 originals stored in the existing WH1 TLS hub and DR snapshot.

Only the authenticated station may stage or finish its own manifest. Search, verification
and retrieval run at the central workbench, never on the exposed station gateway.
"""

from base64 import b64decode, b64encode
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from core.common import Problem, decode, now, require, utc
from pilot import net_hub as hub
from pilot import net_wire as wire
from pilot import unified_proof as proof
from pilot.persist_archive import encode

BLOCK = 256 * 1024
TABLES = {"unified_record", "unified_piece"}


def _exists(c):
    tables = {
        r[0]
        for r in c.execute(
            "select name from sqlite_schema where type='table' and name in ('unified_record','unified_piece')"
        )
    }
    require(not tables or tables == TABLES, 409, "ORIGINAL_DATABASE")
    return bool(tables)


def _init(c):
    # Lazy, atomic extension. A pre-upgrade WH1 database, including a restored one,
    # remains untouched on read-only access.
    if _exists(c):
        return
    c.execute("""create table unified_record(
        attempt text primary key, station text not null, parcel text not null, receipt text not null unique,
        document blob not null, digest text not null, device text not null, received_at text,
        unique(station,parcel))""")
    c.execute("""create table unified_piece(
        attempt text not null references unified_record(attempt), name text not null,
        pos integer not null, raw blob not null, primary key(attempt,name,pos))""")
    c.execute("create index unified_recent on unified_record(received_at desc,attempt)")


def _hash(raw):
    return sha256(raw).hexdigest()


def _doc(row):
    raw = row["document"]
    require(_hash(raw) == row["digest"], 409, "ORIGINAL_DIGEST")
    item = decode(raw)
    meta = item["meta"]
    files = proof.index(meta, item["files"])
    require(
        all(meta[key] == row[key] for key in ("attempt", "station", "receipt", "parcel"))
        and (row["device"] == "LOCAL" or wire.hexkey(row["device"], 32)),
        409,
        "ORIGINAL_DATABASE",
    )
    if row["received_at"]:
        require(
            utc(datetime.fromisoformat(row["received_at"])) == row["received_at"], 409, "ORIGINAL_DATABASE"
        )
    return meta, files


def _find(c, attempt, *, committed=True):
    require(wire.hexkey(attempt, 32), 422, "ORIGINAL_ATTEMPT")
    row = (
        c.execute("select * from unified_record where attempt=?", (attempt,)).fetchone()
        if _exists(c)
        else None
    )
    require(row and (not committed or row["received_at"]), 404, "ORIGINAL_MISSING")
    return row


def _pieces(c, attempt, f, complete=True, start=0):
    h = sha256()
    pos = start
    rows = c.execute(
        "select pos,raw from unified_piece where attempt=? and name=? and pos>=? order by pos",
        (attempt, f["name"], start),
    )
    for offset, raw in rows:
        require(
            offset == pos and pos < f["bytes"] and len(raw) == min(BLOCK, f["bytes"] - pos),
            409,
            "ORIGINAL_OFFSET",
        )
        h.update(raw)
        pos += len(raw)
        yield raw
    if complete:
        require(pos == f["bytes"], 409, "ORIGINAL_INCOMPLETE")
        require(h.hexdigest() == f["sha256"], 409, "ORIGINAL_DIGEST")


def _read(c, attempt, files, name):
    require(type(name) is str and name in files, 404, "ORIGINAL_FILE")
    return b"".join(_pieces(c, attempt, files[name]))


def _check(c, meta, files):
    attempt = meta["attempt"]
    actual = {
        r[0] for r in c.execute("select distinct name from unified_piece where attempt=?", (attempt,))
    }
    require(actual == files.keys(), 409, "ORIGINAL_INCOMPLETE")
    for f in files.values():
        for _ in _pieces(c, attempt, f):
            pass
    proof.verify(meta, files, lambda name: _read(c, attempt, files, name))


def _record(c, row, *, check):
    meta, files = _doc(row)
    if check:
        _check(c, meta, files)
    details = proof.details(lambda name: _read(c, row["attempt"], files, name), meta["station"])
    return dict(
        **meta,
        files=list(files.values()),
        digest=row["digest"],
        received_at=row["received_at"],
        verified=True,
        **details,
    )


def _begin(c, station, device, meta, files):
    proof.index(meta, files)
    require(meta["station"] == station, 403, "NET_AUTH")
    doc = encode(dict(meta=meta, files=files))
    digest = _hash(doc)
    _init(c)
    # One immutable original per station/parcel and one per attempt and signed receipt.
    row = c.execute(
        """select * from unified_record where attempt=? or receipt=? or (station=? and parcel=?)""",
        (meta["attempt"], meta["receipt"], station, meta["parcel"]),
    ).fetchone()
    if row is None:
        c.execute(
            "insert into unified_record values(?,?,?,?,?,?,?,NULL)",
            (meta["attempt"], station, meta["parcel"], meta["receipt"], doc, digest, device),
        )
        return dict(digest=digest, offsets={})
    require(row["digest"] == digest and row["document"] == doc, 409, "ORIGINAL_CONFLICT")
    if row["received_at"]:
        return _record(c, row, check=True)
    offsets = {}
    for f in files:
        h = sha256()
        size = 0
        for raw in _pieces(c, meta["attempt"], f, complete=False):
            h.update(raw)
            size += len(raw)
        if size:
            offsets[f["name"]] = [size, h.hexdigest()]
    return dict(digest=digest, offsets=offsets)


def _append(c, attempt, f, pos, raw):
    name = f["name"]
    require(
        type(pos) is int
        and 0 <= pos < f["bytes"]
        and pos % BLOCK == 0
        and len(raw) == min(BLOCK, f["bytes"] - pos),
        422,
        "ORIGINAL_OFFSET",
    )
    last = c.execute(
        "select pos+length(raw) from unified_piece where attempt=? and name=? order by pos desc limit 1",
        (attempt, name),
    ).fetchone()
    expected = last[0] if last else 0
    if expected == pos:
        c.execute("insert into unified_piece values(?,?,?,?)", (attempt, name, pos, raw))
    else:
        old = c.execute(
            "select raw from unified_piece where attempt=? and name=? and pos=?", (attempt, name, pos)
        ).fetchone()
        require(old and old[0] == raw, 409, "ORIGINAL_OFFSET")
    return dict(pos=pos + len(raw))


def remote(c, station, device, data):
    """Called only inside an authorized net_hub transaction, or by the local workstation."""
    op = data.get("op")
    require(station in proof.STATIONS, 403, "NET_AUTH")
    if op == "begin":
        require(set(data) == {"op", "meta", "files"}, 422, "FIELDS")
        return _begin(c, station, device, data["meta"], data["files"])
    fields = {"op", "attempt", "digest"}
    if op in ("part", "rewind"):
        fields.add("name")
        if op == "part":
            fields.update(("pos", "raw"))
    require(op in ("finish", "part", "rewind") and set(data) == fields, 422, "FIELDS")
    attempt = data["attempt"]
    row = _find(c, attempt, committed=False)
    require(station == row["station"], 403, "NET_AUTH")
    require(row["digest"] == data["digest"], 409, "ORIGINAL_CONFLICT")
    if op == "finish":
        if row["received_at"]:
            return _record(c, row, check=True)
        result = _record(c, row, check=True)
        result["received_at"] = utc(now())
        c.execute(
            "update unified_record set received_at=?, device=? where attempt=?",
            (result["received_at"], device, attempt),
        )
        c.execute("insert into hub_log values(?,?,?,?)", (hub.seconds(), "original", station, device))
        return result
    require(not row["received_at"], 409, "ORIGINAL_CONFLICT")
    meta, files = _doc(row)
    name = data["name"]
    require(type(name) is str and name in files, 422, "ORIGINAL_FILE")
    if op == "rewind":
        # A mismatching staged prefix can be retransmitted. Never erase a committed file.
        c.execute("delete from unified_piece where attempt=? and name=?", (attempt, name))
        return dict(pos=0)
    try:
        raw = b64decode(data["raw"], validate=True)
    except (TypeError, ValueError) as exc:
        raise Problem(422, "ORIGINAL_BLOCK") from exc
    return _append(c, attempt, files[name], data["pos"], raw)


def _folder(folder, meta):
    proof.check_meta(meta)
    wire.private_path(folder)
    require(folder.is_dir(), 422, "ORIGINAL_DIRECTORY")
    allowed = proof.names(meta["station"])
    if meta["station"] == "RC-02":
        allowed.add("intake/other.png")
    dirs = {k.split("/")[0] for k in allowed if "/" in k}
    files = []
    todo = [folder]
    while todo:
        for path in todo.pop().iterdir():
            wire.private_path(path)
            name = path.relative_to(folder).as_posix()
            if path.is_dir():
                require(name in dirs, 422, "ORIGINAL_DIRECTORY")
                todo.append(path)
                continue
            require(name in allowed and path.is_file(), 422, "ORIGINAL_FILE")
            size = path.stat().st_size
            require(0 < size <= proof.MAX[path.suffix], 413, "ORIGINAL_SIZE")
            h = sha256()
            with path.open("rb") as src:
                while raw := src.read(BLOCK):
                    h.update(raw)
            files.append(dict(name=name, bytes=size, sha256=h.hexdigest()))
    files.sort(key=lambda f: f["name"])
    by_name = proof.index(meta, files)
    proof.verify(meta, by_name, lambda name: wire.private_path(folder / name).read_bytes())
    return files


def _send_file(send, folder, f, identity, prefix):
    name = f["name"]
    offset = 0
    with wire.private_path(folder / name).open("rb") as src:
        if prefix:
            require(
                type(prefix) is list
                and len(prefix) == 2
                and type(prefix[0]) is int
                and 0 < prefix[0] <= f["bytes"]
                and wire.hexkey(prefix[1]),
                502,
                "NET_RESPONSE",
            )
            h = sha256()
            while offset < prefix[0]:
                raw = src.read(min(BLOCK, prefix[0] - offset))
                require(raw, 409, "ORIGINAL_DIGEST")
                h.update(raw)
                offset += len(raw)
            if h.hexdigest() != prefix[1]:
                require(send(dict(**identity, op="rewind", name=name)) == dict(pos=0), 502, "NET_RESPONSE")
                offset = 0
                src.seek(0)
        while offset < f["bytes"]:
            raw = src.read(BLOCK)
            require(len(raw) == min(BLOCK, f["bytes"] - offset), 409, "ORIGINAL_DIGEST")
            result = send(
                dict(**identity, op="part", name=name, pos=offset, raw=b64encode(raw).decode("ascii"))
            )
            offset += len(raw)
            require(result == dict(pos=offset), 502, "NET_RESPONSE")
        require(not src.read(1), 409, "ORIGINAL_DIGEST")


def _transfer(send, folder, meta):
    files = _folder(folder, meta)
    doc = dict(meta=meta, files=files)
    identity = dict(attempt=meta["attempt"], digest=_hash(encode(doc)))
    result = send(dict(op="begin", **doc))
    if "offsets" in result:
        offsets = result["offsets"]
        require(type(offsets) is dict and result.get("digest") == identity["digest"], 502, "NET_RESPONSE")
        for f in files:
            _send_file(send, folder, f, identity, offsets.get(f["name"]))
        result = send(dict(op="finish", **identity))
    require(
        result.get("verified") is True
        and result.get("received_at")
        and result.get("digest") == identity["digest"]
        and result.get("files") == files
        and all(result.get(k) == v for k, v in meta.items())
        and all(
            result.get(k) == v
            for k, v in proof.details(
                lambda name: wire.private_path(folder / name).read_bytes(), meta["station"]
            ).items()
        ),
        502,
        "NET_RESPONSE",
    )
    return result


def ingest(home: Path, folder: Path, meta: dict):
    """Local station. Each completed part survives an interruption or a service restart."""

    def send(data):
        with hub.transaction(home) as c:
            return remote(c, meta["station"], "LOCAL", data)

    return _transfer(send, folder, meta)


def upload(node_home: Path, folder: Path, meta: dict):
    """Remote station. Every chunk uses access.json and the existing pinned WH1 TLS authority."""
    row = wire.load(node_home / "access.json")
    pair = wire._check(row)
    proof.check_meta(meta)
    require(pair["station"] == meta["station"], 403, "NET_AUTH")

    def send(data):
        return wire._call(row, wire.ORIGINAL, row["token"], dict(**pair, data=data))

    return _transfer(send, folder, meta)


def list_records(home: Path, station=None, limit=100, *, parcel=None, attempt=None):
    """List committed acknowledgements. Verify or export for a fresh full media audit."""
    require(
        type(limit) is int
        and 1 <= limit <= 1000
        and (station is None or station in proof.STATIONS)
        and (parcel is None or type(parcel) is str)
        and (attempt is None or wire.hexkey(attempt, 32)),
        422,
        "ORIGINAL_QUERY",
    )
    filters = {
        k: v for k, v in dict(station=station, parcel=parcel, attempt=attempt).items() if v is not None
    }
    query = "select * from unified_record where received_at is not null"
    for field in filters:
        query += " and " + field + "=?"
    query += " order by received_at desc,attempt limit ?"
    with hub.transaction(home, read_only=True) as c:
        if not _exists(c):
            return []
        return [_record(c, row, check=False) for row in c.execute(query, (*filters.values(), limit))]


def verify(home: Path, attempt: str):
    with hub.transaction(home, read_only=True) as c:
        return _record(c, _find(c, attempt), check=True)


def read(home: Path, attempt: str, name: str):
    with hub.transaction(home, read_only=True) as c:
        _, files = _doc(_find(c, attempt))
        return _read(c, attempt, files, name)


def export(home: Path, attempt: str, out: Path):
    """Publish a new directory only after validating its signed references and all media."""
    wire.private_path(out)
    require(
        out.parent.is_dir() and not out.exists() and not out.is_relative_to(home), 409, "ORIGINAL_DIRECTORY"
    )
    with (
        hub.transaction(home, read_only=True) as c,
        TemporaryDirectory(dir=out.parent, prefix=".wh1-") as temp,
    ):
        stage = Path(temp) / "bundle"
        row = _find(c, attempt)
        record = _record(c, row, check=True)
        for f in record["files"]:
            path = stage / f["name"]
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as dst:
                for raw in _pieces(c, attempt, f):
                    dst.write(raw)
        require(not wire.private_path(out).exists(), 409, "ORIGINAL_DIRECTORY")
        stage.rename(out)
        return record


def audit(c):
    """Used by snapshot, restore, and independent reconciliation. Never promote partial evidence."""
    if not _exists(c):
        return
    for row in c.execute("select * from unified_record order by attempt"):
        meta, files = _doc(row)
        attempt = meta["attempt"]
        if row["received_at"]:
            _check(c, meta, files)
            yield True, attempt, _hash(encode([row["digest"], row["received_at"], row["device"]]))
        else:
            actual = {
                r[0]
                for r in c.execute("select distinct name from unified_piece where attempt=?", (attempt,))
            }
            require(actual <= files.keys(), 409, "ORIGINAL_DATABASE")
            h = sha256(row["document"])
            for name in sorted(actual):
                h.update(name.encode())
                for raw in _pieces(c, attempt, files[name], complete=False):
                    h.update(sha256(raw).digest())
            yield False, attempt, h.hexdigest()

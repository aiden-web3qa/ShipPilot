"""Read an isolated station's sealed records. Never change a transfer, receipt or object."""

import json
from collections import Counter

from core.common import Problem, digest, require
from edge.manifest import canonical
from edge.seal import fingerprint, resolve
from edge.verify import verify

INVALID = (
    Problem,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    RuntimeError,
    OverflowError,
)


def basis(captured):
    # The manifest is canonical binary data in SQLite. Keep its type and original bytes for verification.
    items = [
        {k: {"binary": v.hex()} if isinstance(v, bytes) else v for k, v in row.items()}
        for row in captured["items"]
    ]
    return digest({**captured, "items": items})


def stamp(path, root):
    require(path.resolve().is_relative_to(root.resolve()) and path.is_file(), 409, "PATH")
    st = path.stat()
    return [str(st.st_size), str(st.st_mtime_ns), str(st.st_ino)]


def capture(env, c, station):
    items = [
        dict(r)
        for r in c.execute(
            """select l.session_id,l.evidence_id,l.state as local_state,m.sha256,m.body,m.sealed_utc,
        t.state,t.manifest_sha256,t.receipt_ref,r.packet,r.objects
        from local_session l left join sealed_manifest m using(tenant,evidence_id)
        left join transfer t using(tenant,evidence_id)
        left join trusted_receipt r using(tenant,evidence_id)
        where l.tenant='DEMO' and l.station=? and
        (l.state in ('SEALED','QUARANTINED') or m.evidence_id is not null or t.evidence_id is not null
         or r.evidence_id is not null) order by m.sealed_utc desc,l.evidence_id""",
            (station,),
        )
    ]
    offline = station in env.supervisor.offline
    for item in items:
        item["files"] = [
            dict(r)
            for r in c.execute(
                """select asset_id,rel_path,file_size,sha256,state from local_asset
            where tenant='DEMO' and evidence_id=? order by seq""",
                (item["evidence_id"],),
            )
        ]
        for f in item["files"]:
            try:
                f["stamp"] = stamp(
                    resolve(env.edge.parent, f["rel_path"]),
                    env.edge.parent / "recordings" / "DEMO" / station / item["evidence_id"],
                )
            except INVALID:
                f["stamp"] = None
        if not offline and item["objects"]:
            try:
                item["versions"] = [
                    stamp(env.storage.path(o["object_ref"], o["version_id"]), env.storage.root)
                    for o in json.loads(item["objects"])
                ]
            except INVALID:
                item["versions"] = None
    return dict(station=station, offline=offline, items=items)


def inspect(env, station, offline, r):
    eid = r["evidence_id"]
    issues: list[str] = []
    row = dict(
        id=eid,
        at=r["sealed_utc"] or "",
        assets=len(r["files"]),
        bytes=sum(max(0, f["file_size"] or 0) for f in r["files"]),
        issues=issues,
    )
    if r["local_state"] != "SEALED" or r["state"] in (None, "QUARANTINED"):
        issues.append("封存或传输状态异常")
    try:
        m = json.loads(r["body"])
        require(
            canonical(m) == r["body"]
            and digest(m) == r["sha256"] == r["manifest_sha256"]
            and (m["station_id"], m["session_id"], m["evidence_id"]) == (station, r["session_id"], eid),
            409,
            "MANIFEST",
        )
    except INVALID:
        issues.append("清单摘要或工位、会话、证据编号不一致")
        return dict(**row, status="DIFFERENCE")
    expected = {a["asset_id"]: a for a in m["assets"]}
    if set(expected) != {f["asset_id"] for f in r["files"]}:
        issues.append("本机文件清单不完整或存在多余文件")
    for n, f in enumerate(r["files"], 1):
        try:
            a = expected[f["asset_id"]]
            path = resolve(env.edge.parent, f["rel_path"])
            root = env.edge.parent / "recordings" / "DEMO" / station / eid
            require(
                path.is_relative_to(root)
                and path.is_file()
                and f["state"] == "HASHED"
                and (f["file_size"], f["sha256"]) == (a["bytes"], a["sha256"]) == fingerprint(path),
                409,
                "FILE",
            )
        except INVALID:
            issues.append(f"本机第 {n} 项文件缺失、不可读或内容不符")
    if r["state"] == "VERIFIED":
        try:
            packet = json.loads(r["packet"])
            objects = json.loads(r["objects"])
            verify(packet, m, "DEMO", objects, env.keys)
            require(packet["body"]["receipt_id"] == r["receipt_ref"], 409, "REF")
        except INVALID:
            issues.append("回执缺失、验签失败或对象版本不符")
        else:
            if not offline:
                for n, o in enumerate(objects, 1):
                    try:
                        path = env.storage.path(o["object_ref"], o["version_id"])
                        require(
                            path.resolve().is_relative_to(env.storage.root.resolve())
                            and path.is_file()
                            and fingerprint(path) == (o["bytes"], o["sha256"]),
                            409,
                            "OBJECT",
                        )
                    except INVALID:
                        issues.append(f"服务端第 {n} 项对象版本缺失、不可读或内容不符")
    elif any(r[k] is not None for k in ("packet", "objects", "receipt_ref")):
        issues.append("传输状态与回执记录矛盾")
    status = "DIFFERENCE" if issues else ("PENDING" if offline or r["state"] != "VERIFIED" else "VERIFIED")
    if status == "PENDING":
        issues.append("离线，待复网核对对象" if offline else "等待上传或签收")
    return dict(**row, status=status)


def run(env, captured):
    station = captured["station"]
    offline = captured["offline"]
    rows = [inspect(env, station, offline, r) for r in captured["items"]]
    counts = Counter(r["status"] for r in rows)
    d, p, v = counts["DIFFERENCE"], counts["PENDING"], counts["VERIFIED"]
    issues: list[str] = []
    if not rows:
        issues.append("暂无封存记录")
    if d:
        issues.append(f"{d} 件存在差异，请保留原件并复核")
    if p:
        issues.append(f"{p} 件待核对")
    metrics = dict(
        checked=len(rows),
        verified=v,
        pending=p,
        differences=d,
        assets=sum(r["assets"] for r in rows),
        bytes=sum(r["bytes"] for r in rows),
        offline=offline,
        rows=rows,
        sha256=digest(rows),
        basis=basis(captured),
    )
    return dict(
        station=station,
        scenario="LEDGER",
        simulated=True,
        field_signed=False,
        production_open=False,
        passed=not issues,
        issues=issues,
        metrics=metrics,
        summary=f"已核对 {len(rows)} 件，一致 {v} 件，待核对 {p} 件，差异 {d} 件。"
        if rows
        else "暂无封存记录，请先在本工位完成一单。",
    )

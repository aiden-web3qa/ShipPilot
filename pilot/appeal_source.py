"""Select only receipt-verified raw top-camera material for the current case."""

import json
import sqlite3
from contextlib import closing
from hashlib import sha256
from uuid import uuid4

from core import cases, grants
from core.common import Problem, digest, now, require, utc
from core.evidence.register import can_see, record
from edge.manifest import canonical
from edge.verify import verify
from pilot import appeal_media

EXAMPLES = {
    "DEMO-FULL": ("完整退件 · 净重核查", "RETURN_REFUND"),
    "DEMO-REFUND": ("仅退款 · 无退件", "REFUND_ONLY"),
    "DEMO-GAP": ("退件画面缺失 · 待补证", "RETURN_REFUND"),
}


def label(cid, kind):
    return dict(
        id=cid,
        kind=kind,
        demo=cid in EXAMPLES,
        label=EXAMPLES[cid][0]
        if cid in EXAMPLES
        else ("仅退款" if kind == "REFUND_ONLY" else "退件") + " · " + cid[5:],
    )


def listing(c):
    examples = [label(k, v[1]) for k, v in EXAMPLES.items()]
    return examples + [
        label("CASE/" + row["return_id"], row["kind"])
        for row in c.execute(
            "select return_id,kind from return_case where shop_id='SHOP-A' order by return_id"
        )
    ]


def identify(c, cid):
    if cid in EXAMPLES:
        return label(cid, EXAMPLES[cid][1])
    require(cid.startswith("CASE/"), 404, "NOT_VISIBLE")
    return label(cid, cases.case(c, cid[5:], ["SHOP-A"], False)["kind"])


def verified_objects(c, x, e):
    eid = str(e["evidence_id"])
    can_see(c, x, record(c, eid))
    m = e["manifest"]
    require(
        canonical(m) == bytes(e["canonical_manifest"])
        and digest(m) == e["manifest_sha256"]
        and m["evidence_id"] == eid,
        409,
        "SOURCE_CHANGED",
    )
    files = c.execute("select * from asset where evidence_id=%s order by seq", (eid,)).fetchall()
    objs = [
        dict(
            asset_id=str(a["asset_id"]),
            bytes=a["n_bytes"],
            sha256=a["sha256"],
            object_ref=a["object_ref"],
            version_id=a["version_id"],
        )
        for a in files
    ]
    receipt = c.execute(
        "select * from receipt where evidence_id=%s and signed_at is not null", (eid,)
    ).fetchone()
    require(receipt, 409, "NO_RECEIPT")
    packet = dict(body=json.loads(bytes(receipt["canonical_body"])), signature_b64=receipt["signature_b64"])
    return m, objs, packet


def local_recording(env, m, packet):
    # Only the local simulator's sealed bytes may use its known mask geometry.
    with closing(sqlite3.connect(env.edge.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute(
            """select s.body,t.packet from sealed_manifest s join trusted_receipt t using(tenant,evidence_id)
          join local_session l using(tenant,evidence_id) where s.tenant='DEMO' and s.evidence_id=?
          and l.station=? and l.session_id=? and l.state='SEALED'""",
            (m["evidence_id"], m["station_id"], m["session_id"]),
        ).fetchone()
        return bool(row and row[0] == canonical(m) and json.loads(row[1]) == packet)


def material(env, c, x, cid, need_bytes):
    """Run the exact case / version / object checks at build, approval and retrieval."""
    gate = grants.gate(c, "SHOP-A", "read")
    if cid in EXAMPLES:
        kind = EXAMPLES[cid][1]
        sides = ["ship", "return"] if cid == "DEMO-FULL" else ["ship"]
        videos = {s: appeal_media.demo_video(s) for s in sides} if need_bytes else {}
        weights = dict(
            ship_g=2000,
            return_g=1650 if cid == "DEMO-FULL" else None,
            refund_only=kind == "REFUND_ONLY",
            comparable=cid == "DEMO-FULL",
        )
        issues = ["退件画面缺失，等待补证。"] if cid == "DEMO-GAP" else []
        return dict(
            weights=weights,
            issues=issues,
            videos=videos,
            stamp=digest([cid, gate["revision"], "sim-v1"]),
            mapping={
                side: dict(sha256=sha256(raw).hexdigest(), sample=True) for side, raw in videos.items()
            },
        )
    require(cid.startswith("CASE/"), 404, "NOT_VISIBLE")
    r = cases.case(c, cid[5:], ["SHOP-A"])
    rows, flags, stamp = grants.stamp(c, r)
    issues = []
    if flags:
        issues.append("材料已冻结或正在改绑。")
    if r["status"] in ("NEED_INFO", "CANCELLED", "CLOSED"):
        issues.append("案件待补证、已撤销或已关闭。")
    if not r["deadline_at"] or r["deadline_at"] <= now():
        issues.append("案件期限缺失或已经截止。")
    refund = r["kind"] == "REFUND_ONLY"
    detail = cases.detail(c, r)
    full = False
    if r["latest_eval_id"]:
        ev = c.execute(
            "select input_snapshot from evaluation where eval_id=%s and return_id=%s",
            (r["latest_eval_id"], r["return_id"]),
        ).fetchone()
        full = bool(ev and ev["input_snapshot"]["scope"] == "FULL")
    if not refund and not (full and detail["active_receipts"] and detail["inspection_ids"]):
        issues.append("未完成退件交接、人工查验或整单范围核查。")
    videos = {}
    mapping = {}
    weights = dict(ship_g=None, return_g=None, refund_only=refund, comparable=False)
    for side, purpose, title in (("ship", "SHIPMENT", "发货"), ("return", "RETURN", "退件")):
        if side == "return" and refund:
            continue
        selected = [e for e in rows if e["manifest"]["purpose"] == purpose]
        if len(selected) != 1:
            issues.append(title + "材料缺失或存在多件，需人工核对。")
            continue
        e = selected[0]
        if (
            e["integrity"] != "VERIFIED"
            or e["binding_status"] != "BOUND"
            or (side == "return" and not e["intake_id"])
        ):
            issues.append(title + "材料尚未签收或归属未确认。")
            continue
        m, objs, packet = verified_objects(c, x, e)
        verify(packet, m, x.tenant, objs, env.keys)
        if not local_recording(env, m, packet):
            issues.append(title + "原片未能与本次模拟工位封存记录对应，无法套用遮罩。")
            continue
        if e["missing_items"] or e["completeness"] != "COMPLETE":
            issues.append(title + "材料不完整。")
        if m["clock_status"] not in ("SYNCED", "UNKNOWN"):
            issues.append(title + "时钟状态异常。")
        weights[side + "_g"] = m["weight"]["net_weight_g"]
        if weights[side + "_g"] is None:
            issues.append(title + "净重缺失。")
        raw = [
            o
            for a, o in zip(m["assets"], objs, strict=True)
            if a["role"] == "VIDEO" and a["view"] == "top" and not a.get("source_asset_id")
        ]
        if len(raw) != 1:
            issues.append(title + "主摄原片缺失或分段，需人工选材。")
            continue
        obj = raw[0]
        mapping[side] = dict(
            asset_id=obj["asset_id"],
            evidence_id=m["evidence_id"],
            sha256=obj["sha256"],
            version=obj["version_id"],
            mapping=e["mapping_version"],
            recorded_at=m["recorded_at"],
            clock_status=m["clock_status"],
        )
        path = env.storage.path(obj["object_ref"], obj["version_id"])
        require(
            path.is_file()
            and not path.is_symlink()
            and path.resolve().is_relative_to(env.storage.root.resolve())
            and path.stat().st_size == obj["bytes"] <= 64 * 1024**2,
            409,
            "SOURCE_CHANGED",
        )
        if need_bytes:
            data = path.read_bytes()
            require(sha256(data).hexdigest() == obj["sha256"], 409, "SOURCE_CHANGED")
            videos[side] = data
        mapping[side]["mtime"] = str(path.stat().st_mtime_ns)
    weights["comparable"] = (
        not refund and full and all(weights[k] is not None for k in ("ship_g", "return_g"))
    )
    return dict(
        weights=weights,
        issues=issues,
        videos=videos,
        mapping=mapping,
        stamp=digest(
            [
                stamp,
                gate["revision"],
                mapping,
                weights,
                issues,
                utc(r["deadline_at"]) if r["deadline_at"] else None,
            ]
        ),
    )


def source(env, c, x, cid, need_bytes=False):
    try:
        return material(env, c, x, cid, need_bytes)
    except Problem:
        raise
    except (ValueError, TypeError, OSError, KeyError, IndexError, AttributeError, sqlite3.Error) as exc:
        raise Problem(409, "SOURCE_CHANGED") from exc


def prepare(src, options):
    spec: dict = dict(src["weights"], **options, reference=uuid4().hex[:8].upper())
    videos = src["videos"]
    slots: list[dict | None] = [None, None, None]
    clips = {}
    for side, raw in videos.items():
        clips[side] = appeal_media.inspect_video(raw)
        idx = slice(0, 2) if side == "ship" else slice(2, 3)
        slots[idx] = appeal_media.locate(raw, spec["positions"][idx])
    require(
        spec["mark"] == "NONE" or ("return" if spec["mark"] == "RETURN" else "ship") in clips,
        422,
        "MISSING_FRAME",
    )
    issues = list(src["issues"])
    if slots[0] and slots[0] == slots[1]:
        issues.append("发货称重和封箱选中了同一帧，请重新选帧。")
    files = appeal_media.render(spec, videos)
    return dict(
        spec=spec,
        frames=slots,
        clips=clips,
        issues=issues,
        files=files,
        stamp=src["stamp"],
        mapping=src["mapping"],
    )

"""Internal rehearsal package, separate from platform submission and the legacy appeal workflow."""

import base64
import hashlib
import io
import json
from zipfile import ZIP_STORED, ZipFile, ZipInfo

import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from core.common import require
from pilot import dossier_store as store
from pilot.dossier_book import fact, relevant

MAX_BYTES = 96 * 1024 * 1024
DECISIONS = {"AGREE": "建议支持申请", "DISPUTE": "建议申诉", "MORE": "需要补证"}
DOMAIN = b"WH1/rehearsal/dossier/1\x00"


def picture(encoded):
    from PIL import Image, ImageOps

    try:
        require(isinstance(encoded, str) and 0 < len(encoded) <= 2800000, 422, "DOSSIER_PHOTO")
        raw = base64.b64decode(encoded, validate=True)
        require(len(raw) <= 2097152, 422, "DOSSIER_PHOTO")
        with Image.open(io.BytesIO(raw), formats=("PNG", "JPEG")) as im:
            require(
                im.width * im.height <= 4000000
                and max(im.size) <= 4096
                and not getattr(im, "is_animated", False),
                422,
                "DOSSIER_PHOTO",
            )
            im.verify()
        with Image.open(io.BytesIO(raw), formats=("PNG", "JPEG")) as im:
            clean = ImageOps.exif_transpose(im).convert("RGB")
            clean.info.clear()
            out = io.BytesIO()
            clean.save(out, format="PNG")
            value = out.getvalue()
            require(len(value) <= 4194304, 422, "DOSSIER_PHOTO")
            return value, hashlib.sha256(raw).hexdigest()
    except (
        Image.DecompressionBombError,
        OSError,
        ValueError,
        TypeError,
        SyntaxError,
        OverflowError,
    ) as exc:
        from core.common import Problem

        raise Problem(422, "DOSSIER_PHOTO") from exc


def render(c, env, scope, order, case, events):
    cid = str(case["id"])
    files = {}
    source, oid = scope
    mock = source == "SIM"
    ticket = f"MO-{int(oid):08d}" if mock else oid
    label = f"MA-{int(cid):08d}" if mock else cid
    lines = [
        "WH1 订单与售后证据核对单",
        "仅供内部模拟演练，未提交平台，不作为现场签收或退款凭据。",
        f"订单号  {ticket}    售后号  {label}",
        f"来源  {source}    下单时间  {order['ordered']}",
    ]
    if mock:
        lines.extend(
            [
                f"申请金额  {case['cents'] / 100:.2f} 元    场景  {case['scenario']}",
                f"账面发货净重  {order.get('net')} 克",
            ]
        )
    if case["kind"] in ("REFUND", "REFUND_ONLY"):
        lines.append("本次仅退款，无需实物退回。")
    history = []
    for e in relevant(events, cid):
        if e["action"] in ("prepare", "release", "export"):
            continue
        body = e["body"]
        action = e["action"]
        history.append({k: v for k, v in e.items() if k != "request_hash"})
        label_at = f"{e['at']}  {e['actor']}  "
        if action in ("seal", "submit"):
            source_files = store.checked_files(c, e)
            prefix = ("return" if e["cid"] else "shipping") if action == "seal" else f"claim/{e['version']}"
            for name, v in source_files.items():
                files[prefix + "/" + name] = v
        if action == "seal":
            lines.append(
                label_at + f"{body['station']} 采集净重 {body['net_g']} 克  回执 {body['receipt']}"
            )
            if body.get("weights"):
                x = body["weights"]
                lines.append(
                    f"商品实称 {x['goods_g']} 克，包装 {x['packaging_g']} 克，冰袋 {x['ice_g']} 克，其他 {x['other_g']} 克"
                )
        else:
            title = {
                "submit": "售后补证",
                "judge": "风险复核",
                "request": "申请制包",
                "approve": "主管批准",
                "reject": "退回重核",
                "withdraw": "撤回授权",
            }[action]
            lines.append(label_at + title + "  " + DECISIONS.get(body.get("decision"), ""))
        if body.get("note"):
            lines.append(body["note"])
        if body.get("warnings"):
            lines.extend(body["warnings"])
    lines.append("模拟工位读数与订单账面值分别保存。明细、录像、照片及回执请按清单核对。")
    files["review.txt"] = ("\n".join(lines) + "\n").encode("utf-8-sig")
    files["case.json"] = json.dumps(
        dict(
            source=scope[0],
            oid=oid,
            cid=cid,
            simulated=True,
            production_open=False,
            order=fact(order, case),
            history=history,
        ),
        ensure_ascii=False,
        indent=2,
    ).encode()
    require(sum(map(len, files.values())) <= MAX_BYTES, 409, "DOSSIER_LIMIT")
    key = env.anchor_sign
    pub = key.public_key().public_bytes_raw()
    manifest = dict(
        format="wh1-dossier/1",
        source=scope[0],
        oid=oid,
        cid=cid,
        simulated=True,
        field_signed=False,
        approved=history[-1]["checksum"],
        files=store.inventory(files),
    )
    payload = rfc8785.dumps(manifest)
    files["manifest.json"] = payload
    files["proof.json"] = rfc8785.dumps(
        dict(public_key=pub.hex(), signature=key.sign(DOMAIN + payload).hex())
    )
    out = io.BytesIO()
    with ZipFile(out, "w", compression=ZIP_STORED) as z:
        for name, v in sorted(files.items()):
            z.writestr(ZipInfo(name), v)
    raw = out.getvalue()
    pin = hashlib.sha256(pub).hexdigest()
    verify(raw, pin)
    return raw, pin


def verify(raw, pin):
    """Validate before extraction. Trust comes only from the independent workstation pin."""
    from pilot import unified_proof

    with ZipFile(io.BytesIO(raw)) as z:
        names = z.namelist()
        store.one(len(names) == len(set(names)) and len(names) <= 512)
        store.one(sum(x.file_size for x in z.infolist()) <= MAX_BYTES + 1048576)
        store.one(all(x.compress_type == ZIP_STORED for x in z.infolist()))
        proof = json.loads(z.read("proof.json"))
        pub = bytes.fromhex(proof["public_key"])
        store.one(hashlib.sha256(pub).hexdigest() == pin)
        payload = z.read("manifest.json")
        Ed25519PublicKey.from_public_bytes(pub).verify(bytes.fromhex(proof["signature"]), DOMAIN + payload)
        manifest = json.loads(payload)
        items = {name: z.read(name) for name in names if name not in ("manifest.json", "proof.json")}
        store.one(manifest["files"] == store.inventory(items) and manifest["format"] == "wh1-dossier/1")
        report = json.loads(items["case.json"])
        store.one(
            all(report[k] == manifest[k] for k in ("source", "oid", "cid", "simulated"))
            and report["simulated"] is True
        )
        stages = report["history"]
        store.one(stages[-1]["action"] == "approve" and stages[-1]["checksum"] == manifest["approved"])
        legs = []
        for event in stages:
            if event["action"] == "seal":
                b = event["body"]
                folder = "return/" if event["cid"] else "shipping/"
                legs.append(folder)
                meta = {k: b[k] for k in unified_proof.META}
                pieces = {
                    name[len(folder) :]: buf for name, buf in items.items() if name.startswith(folder)
                }
                idx = unified_proof.index(meta, store.inventory(pieces))
                unified_proof.verify(meta, idx, pieces.__getitem__)
        physical = report["order"]["case"]["kind"] in ("RETURN", "RETURN_REFUND")
        store.one(sorted(legs) == (["return/", "shipping/"] if physical else ["shipping/"]))
        return manifest

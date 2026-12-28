"""Freeze, recheck, and issue only short-lived, actor-bound accesses."""

import json
from datetime import datetime, timedelta
from uuid import uuid4

from psycopg.types.json import Jsonb

from core import cases, uow
from core.common import digest, now, require, utc
from core.evidence.register import can_see, record
from edge.verify import verify

EXPORT_ROLES = ("SUPERVISOR", "APPEAL")


def gate(c, shop, k):
    cfg = c.execute("select * from service_gate where shop_id=%s", (shop,)).fetchone()
    require(cfg and cfg[k + "_enabled"], 503, "GATE_CLOSED")
    return cfg


def shape(j):
    return dict(
        export_id=str(j["export_id"]),
        snapshot_id=str(j["snapshot_id"]),
        status=j["status"],
        zip_sha256=j["zip_sha256"],
        version=j["version"],
        blocking_reasons=j["blocking_reasons"],
        expires_at=utc(j["expires_at"]) if j["expires_at"] else None,
    )


def find(c, ex, lock=False):
    j = c.execute(
        "select * from export_job where export_id=%s" + (" for update" if lock else ""), (ex,)
    ).fetchone()
    require(j, 404, "NOT_VISIBLE")
    return j


def authorized(c, x, ref):
    return cases.case(c, ref, cases.shops(c, x, EXPORT_ROLES), False)


def approval(c, s):
    if s["purpose"] == "INTERNAL":
        return True
    cfg = c.execute("select submission_enabled from service_gate where shop_id=%s", (s["shop"],)).fetchone()
    return bool(
        cfg
        and cfg["submission_enabled"]
        and c.execute(
            """select 1 from export_approval where approval_id=%s and shop_id=%s and valid_until>clock_timestamp() and revoked_at is null and approved_input=%s and approved_by<>%s and recipient=%s""",
            (s["approval"], s["shop"], s["approval_input"], s["actor"], s["recipient"]),
        ).fetchone()
    )


def stamp(c, r):
    m = cases.material(c, r)
    ids = [str(a["evidence_id"]) for a in m]
    flags = set()
    if c.execute(
        "select 1 from hold where evidence_id=any(%s::uuid[]) and released_at is null", (ids,)
    ).fetchone():
        flags.add("FROZEN")
    if c.execute(
        "select 1 from binding_task where evidence_id=any(%s::uuid[]) and status='PENDING'", (ids,)
    ).fetchone():
        flags.add("MAPPING")
    versions = [
        (str(b["asset_id"]), b["version_id"], b["sha256"], b["n_bytes"])
        for b in c.execute(
            "select * from asset where evidence_id=any(%s::uuid[]) order by asset_id", (ids,)
        )
    ]
    return (
        m,
        sorted(flags),
        digest(
            [
                r["version"],
                str(r["latest_eval_id"]),
                [
                    (
                        str(a["evidence_id"]),
                        a["version"],
                        a["mapping_version"],
                        a["integrity"],
                        a["manifest_sha256"],
                    )
                    for a in m
                ],
                sorted(flags),
                versions,
            ]
        ),
    )


def valid(c, r, s):
    return r["version"] == s["case_version"] and stamp(c, r)[2] == s["stamp"] and approval(c, s)


def freeze(c, x, b, deps):
    rid = b["return_id"]
    r = cases.case(c, rid, cases.shops(c, x, EXPORT_ROLES))
    cases.current(r, b)
    gate(c, r["shop_id"], "write")
    require(deps.exports, 503, "NO_RENDERER")
    require(
        b["template_version"] == "DEMO-PREVIEW-1" and b["redaction_version"] == "DEMO-1",
        422,
        "UNKNOWN_TEMPLATE",
    )
    require(0 < len(b["dispute"].strip()) <= 200 and len(b["evidence_ids"]) <= 12, 422, "EXPORT_LIMIT")
    sources, flags, seal = stamp(c, r)
    group = {str(i["evidence_id"]): i for i in sources}
    require(
        len(b["evidence_ids"]) == len(group) and set(b["evidence_ids"]) == set(group),
        409,
        "MATERIAL_SET_CHANGED",
    )
    if any(sum(m["manifest"]["purpose"] == role for m in sources) > 1 for role in ("SHIPMENT", "RETURN")):
        flags.append("MULTIPLE")
    info = cases.detail(c, r)
    evalrow = c.execute(
        "select input_snapshot from evaluation where eval_id=%s", (r["latest_eval_id"],)
    ).fetchone()
    whole = bool(evalrow and evalrow["input_snapshot"]["scope"] == "FULL")
    if r["kind"] == "RETURN_REFUND" and (not info["active_receipts"] or not info["inspection_ids"]):
        flags.append("MISSING_MEDIA")
    if r["status"] in ("NEED_INFO", "CANCELLED"):
        flags.append("NEED_INFO")
    if not any(a["manifest"]["purpose"] == "SHIPMENT" for a in sources):
        flags.append("MISSING_MEDIA")
    if r["kind"] == "RETURN_REFUND" and not whole:
        flags.append("SCOPE")
    ex, sid = str(uuid4()), str(uuid4())
    snap = dict(
        case_version=r["version"],
        snapshot_id=sid,
        purpose=b["purpose"],
        shop=r["shop_id"],
        platform=b["platform"],
        actor=x.actor,
        template=b["template_version"],
        redaction=b["redaction_version"],
        tail="***" + r["order_id"][-4:] if len(r["order_id"]) > 4 else "***",
        state=r["status"],
        whole=whole,
        refund_only=r["kind"] == "REFUND_ONLY",
        stamp=seal,
        approval=b["approval_id"],
        recipient=None,
        topic=b["dispute"]
        if b["dispute"] in ("核对称量范围与缺失材料", "封签核对", "货品数量核对", "核对净重差异")
        else "核对退件依据",
        dispute_ref=digest(b["dispute"]),
        sources=[],
    )
    for eid in b["evidence_ids"]:
        e = group[eid]
        can_see(c, x, record(c, eid))
        m = e["manifest"]
        w = m["weight"]
        rows = c.execute("select * from asset where evidence_id=%s order by seq", (eid,)).fetchall()
        objs = [
            dict(
                asset_id=str(a["asset_id"]),
                bytes=a["n_bytes"],
                sha256=a["sha256"],
                object_ref=a["object_ref"],
                version_id=a["version_id"],
            )
            for a in rows
        ]
        if e["integrity"] == "VERIFIED":
            row = c.execute(
                "select * from receipt where evidence_id=%s and signed_at is not null", (eid,)
            ).fetchone()
            require(row, 409, "NO_RECEIPT")
            verify(
                dict(body=json.loads(bytes(row["canonical_body"])), signature_b64=row["signature_b64"]),
                m,
                x.tenant,
                objs,
                deps.exports.keys,
            )
        else:
            flags.append("UNVERIFIED")
        if e["missing_items"] or e["completeness"] != "COMPLETE":
            flags.append("MISSING_MEDIA")
        if w["net_weight_g"] is None:
            flags.append("WEIGHT")
        if e["binding_status"] != "BOUND":
            flags.append("MAPPING")
        if b["purpose"] == "SUBMISSION" and m["clock_status"] != "SYNCED":
            flags.append("CLOCK")
        for a, k in zip(objs, m["assets"], strict=True):
            a.update(role=k["role"], time=k["captured_at"])
        snap["sources"].append(
            dict(
                eid=eid,
                sha=e["manifest_sha256"],
                mapping=e["mapping_version"],
                version=e["version"],
                purpose=m["purpose"],
                objects=objs,
                verified=e["integrity"] == "VERIFIED",
                missing=e["missing_items"],
                time=m["recorded_at"],
                clock=m["clock_status"],
                gross=w["gross_weight_g"],
                net=w["net_weight_g"],
                packaging=w["packaging_g"],
                ice=w["ice_g"],
                other=w["other_tare_g"],
                weight_version=w["weight_version"],
            )
        )
    snap["approval_input"] = digest([b, seal])
    if b["purpose"] == "SUBMISSION":
        ref = c.execute(
            "select recipient from export_approval where approval_id=%s and shop_id=%s",
            (b["approval_id"], r["shop_id"]),
        ).fetchone()
        if ref:
            snap["recipient"] = ref["recipient"]
        if not approval(c, snap):
            flags.extend(["UNAPPROVED", "PLATFORM_NOT_VERIFIED"])
    elif flags:
        flags.append("PLATFORM_NOT_VERIFIED")
    snap["issues"] = sorted(set(flags))
    j = c.execute(
        """insert into export_job values(%s,%s,%s,%s,1,%s,%s,%s,'QUEUED',null,null,null,'[]') returning *""",
        (x.tenant, ex, rid, r["version"], sid, Jsonb(snap), b["purpose"]),
    ).fetchone()
    c.execute(
        "insert into job(tenant_id,job_id,kind,business_key,input_ref,state) values(%s,%s,'EXPORT',%s,%s,'WAIT')",
        (x.tenant, uuid4(), ex, Jsonb(dict(export_id=ex, shop=r["shop_id"]))),
    )
    return shape(j)


def withdraw(c, x, j, why):
    ex = j["export_id"]
    c.execute(
        "update access_grant set revoked_at=clock_timestamp() where export_id=%s and revoked_at is null",
        (ex,),
    )
    changed = c.execute(
        """update export_job set version=version+1,status=%s where export_id=%s returning *""", (why, ex)
    ).fetchone()
    c.execute("update delivery set correction_due=true where export_id=%s", (ex,))
    corrections(c, x, [ex])
    return changed


def corrections(c, x, ids):
    for d in c.execute(
        """select d.*,j.return_id from delivery d join export_job j using(tenant_id,export_id) where d.correction_due and not exists(select 1 from correction k where k.tenant_id=d.tenant_id and k.delivery_id=d.delivery_id) and d.export_id=any(%s::uuid[])""",
        (ids,),
    ):
        r = cases.case(c, d["return_id"])
        task = cases.notify(c, x, r, "已外发材料变更，请联系接收人并登记通知")
        c.execute(
            """insert into correction select tenant_id,%s,%s,owner_id,due_at,null,null from assignment where task_id=%s on conflict do nothing""",
            (d["delivery_id"], d["payload"].get("recipient_ref", "UNKNOWN"), task),
        )


def notice(c, x, did, ref):
    """Log an operator's existing notice reference. No mail or platform calls."""
    from core import audit

    require(isinstance(ref, str) and 0 < len(ref.strip()) <= 120, 422, "NOTICE_REFERENCE")
    r = c.execute(
        """select k.*,j.return_id from correction k
                   join delivery d using(tenant_id,delivery_id) join export_job j using(tenant_id,export_id)
                   where k.delivery_id=%s for update of k""",
        (did,),
    ).fetchone()
    require(r, 404, "NOT_VISIBLE")
    cases.case(c, r["return_id"], cases.shops(c, x, ("SUPERVISOR",)), False)
    if r["notified_at"]:
        require(r["notice_ref"] == ref, 409, "NOTICE_RECORDED")
    else:
        r = c.execute(
            "update correction set notice_ref=%s,notified_at=clock_timestamp() where delivery_id=%s returning *",
            (ref, did),
        ).fetchone()
        audit.append(c, x, "CORRECTION_NOTICE", did, dict(reference_sha256=digest(ref)))
    return dict(delivery_id=did, notified_at=utc(r["notified_at"]), notice_ref=ref)


def get_export(c, x, ex):
    j = find(c, ex)
    authorized(c, x, j["return_id"])
    r = cases.case(c, j["return_id"])
    j = find(c, ex, True)
    if j["status"] in ("READY", "PREVIEW_ONLY"):
        if j["expires_at"] <= now():
            j = withdraw(c, x, j, "EXPIRED")
        elif not valid(c, r, j["snapshot"]):
            j = withdraw(c, x, j, "REVOKED")
    return shape(j)


def ready(c, r, j, v):
    require(
        j["version"] == v
        and j["status"] == "READY"
        and j["expires_at"] > now()
        and valid(c, r, j["snapshot"]),
        409,
        "EXPORT_UNAVAILABLE",
    )


def access(c, x, op, b, rights, deps):
    from worker.bundle import verify as verify_pack

    view = op == "requestView"
    ref = b["_target"]
    if view:
        r = cases.case(c, ref, rights)
        cases.current(r, b)
        require(b["purpose"] in ("VIEW", "REVIEW", "INTERNAL"), 422, "PURPOSE")
        require(
            any(
                str(a["evidence_id"]) == b["evidence_id"] and a["integrity"] == "VERIFIED"
                for a in cases.material(c, r)
            ),
            409,
            "NO_MATERIAL",
        )
        e = record(c, b["evidence_id"])
        can_see(c, x, e)
        a = c.execute(
            "select * from asset where evidence_id=%s and asset_id=%s and verified_at is not null and version_id=%s",
            (b["evidence_id"], b["asset_id"], b["asset_version"]),
        ).fetchone()
        require(a, 409, "ASSET_CHANGED")
        scope = "VIEW"
        v = a["version_id"]
        meta = dict(
            return_id=ref,
            eid=b["evidence_id"],
            mapping=e["mapping_version"],
            case_version=r["version"],
            purpose=b["purpose"],
        )
    else:
        r = cases.case(c, find(c, ref)["return_id"], rights)
        j = find(c, ref, True)
        if op == "revokeExport":
            require(
                j["version"] == b["export_version"]
                and j["status"] not in ("REVOKED", "EXPIRED")
                and b["reason"].strip(),
                409,
                "VERSION",
            )
            return shape(withdraw(c, x, j, "REVOKED"))
        ready(c, r, j, b["export_version"])
        s = j["snapshot"]
        require(
            b["recipient_ref"].strip()
            and (s["purpose"] == "INTERNAL" or s["recipient"] == b["recipient_ref"]),
            403,
            "RECIPIENT",
        )
        if op == "recordDelivery":
            require(
                j["purpose"] == "SUBMISSION" and datetime.fromisoformat(b["submitted_at"]) <= now(),
                409,
                "NOT_SUBMISSION",
            )
            require(deps.exports, 503, "GATEWAY_OFFLINE")
            data = deps.exports.read(j, "zip")
            available = {
                a["name"]: a["sha256"] for a in verify_pack(data, deps.exports.key.public_key())["files"]
            }
            available["archive.zip"] = j["zip_sha256"]
            require(
                b["files"]
                and len(set(f["name"] for f in b["files"])) == len(b["files"])
                and all(available.get(f["name"]) == f["sha256"] for f in b["files"]),
                422,
                "FILE_SET",
            )
            d = c.execute(
                "insert into delivery values(%s,%s,%s,%s,%s,%s,false) on conflict do nothing returning *",
                (x.tenant, uuid4(), ref, b["reference"], b["submitted_at"], Jsonb(b)),
            ).fetchone()
            if not d:
                d = c.execute("select * from delivery where reference=%s", (b["reference"],)).fetchone()
                require(d and d["payload"] == b, 409, "REFERENCE_USED")
            return dict(delivery_id=str(d["delivery_id"]), correction_due=d["correction_due"])
        require(b["purpose"] == j["purpose"] and b["reason"].strip(), 409, "PURPOSE")
        v = str(j["version"])
        meta = dict(
            return_id=r["return_id"], purpose=b["purpose"], recipient=b["recipient_ref"], reason=b["reason"]
        )
        scope = b["purpose"] + "_DOWNLOAD"
    cfg = gate(c, r["shop_id"], "read")
    meta["gate"] = cfg["revision"]
    gid = str(uuid4())
    until = now() + timedelta(minutes=3)
    c.execute(
        "insert into access_grant values(%s,%s,%s,%s,%s,%s,%s,%s,%s,null)",
        (x.tenant, gid, x.actor, None if view else ref, b.get("asset_id"), scope, v, Jsonb(meta), until),
    )
    return dict(grant_id=gid, expires_at=utc(until), resource_version=v, scope=scope)


def execute(db, deps, x, op, idem, b, output, code):
    def auth(c, x, b):
        rights = cases.shops(c, x, ("SUPERVISOR", "REVIEWER") if op == "requestView" else EXPORT_ROLES)
        rid = (
            b["return_id"]
            if op == "requestExport"
            else b["_target"]
            if op == "requestView"
            else find(c, b["_target"])["return_id"]
        )
        r = cases.case(c, rid, rights, False)
        if op not in ("requestView", "grantExport", "revokeExport"):
            gate(c, r["shop_id"], "write")
        return rights, r

    def apply(c, x, b, a):
        rights, r = a
        result = freeze(c, x, b, deps) if op == "requestExport" else access(c, x, op, b, rights, deps)
        return uow.Effect(
            result,
            op,
            r["return_id"],
            r["version"],
            "MATERIAL_ACTION",
            dict(action=op),
            dict(shop_id=r["shop_id"]),
        )

    def restore(c, x, b, a, prev):
        if "grant_id" in prev:
            require(
                c.execute(
                    "select 1 from access_grant where grant_id=%s and revoked_at is null and expires_at>now()",
                    (prev["grant_id"],),
                ).fetchone(),
                409,
                "GRANT_EXPIRED",
            )
        if "export_id" in prev:
            return get_export(c, x, prev["export_id"])
        return prev

    return uow.execute(db, x, op, idem, b, output, code, auth, apply, restore)

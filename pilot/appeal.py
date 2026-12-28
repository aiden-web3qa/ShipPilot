"""Isolated case ledger for H04/H05. External delivery is never enabled."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

from core.common import Problem, digest, now, require, utc
from pilot import appeal_pack as pack
from pilot import gate

FLAGS = dict(simulated=True, production_open=False, field_signed=False)
FORMAT = "appeal-rehearsal/1"
DEFAULT = dict(
    positions=[25, 85, 55], mask="STANDARD", mark="NONE", x=50, y=50, note="WEIGHT", compact=False
)
ACTIVE = ("PREVIEW", "PENDING", "APPROVED", "SUBMITTED", "UNCERTAIN")
PERMIT = ("APPROVED", "SUBMITTED")
STAFF = ("SUPERVISOR",)


def pin(key):
    return sha256(key.public_key().public_bytes_raw()).hexdigest()


@contextmanager
def database(env):
    path = env.root / "appeal.sqlite3"
    if getattr(env, "edge_ready", False):
        db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=10)
    else:
        db = sqlite3.connect(path, timeout=10)
    try:
        db.row_factory = sqlite3.Row
        if getattr(env, "persistent", False):
            db.execute("pragma journal_mode=wal")
            db.execute("pragma synchronous=full")
            db.execute("pragma foreign_keys=on")
        with db:
            db.execute("begin immediate")
            yield db
    finally:
        db.close()


def install(env):
    with database(env) as db:
        for stmt in (
            "create table if not exists dossier(id text primary key,body text not null,head text not null)",
            "create table if not exists event(id text,seq integer,body text not null,primary key(id,seq))",
            "create table if not exists artifact(ref text,name text,payload blob not null,primary key(ref,name))",
            "create table if not exists request(actor text,idem text,fp text,response text,primary key(actor,idem))",
            "create table if not exists receipt(ref text primary key,packet text not null)",
            "create table if not exists permit(token text primary key,id text,ref text,actor text,name text,expires text)",
            """create table if not exists reader(ref text,participant integer,actor text,token text,started real,
                result text,primary key(ref,participant))""",
        ):
            db.execute(stmt)


def initial(case):
    return dict(
        **case,
        **FLAGS,
        revision=0,
        reference=None,
        status="DRAFT",
        platform="SIM",
        spec=dict(
            **DEFAULT,
            ship_g=None,
            return_g=None,
            refund_only=case["kind"] == "REFUND_ONLY",
            comparable=False,
            reference=None,
        ),
        clips={},
        frames=[None] * 3,
        issues=[],
        files=[],
        deliver=[],
        stamp=None,
        mapping={},
        meta=None,
        requester=None,
        approver=None,
        expires_at=None,
        receipt=None,
        previous=None,
        zip_sha256=None,
        message="",
        preview=False,
        reading=dict(answered=0, correct=0, gross=0, used=[]),
    )


def check_chain(st, history, head):
    prev = None
    revision = 0
    for i, event in enumerate(history, 1):
        require(
            event["seq"] == i
            and event["prev"] == prev
            and event["id"] == st["id"]
            and event["revision"] - revision in (0, 1),
            409,
            "APPEAL_CHAIN",
        )
        prev = digest(event)
        revision = event["revision"]
    require(
        prev == head and revision == st["revision"] and (not history or history[-1]["state"] == digest(st)),
        409,
        "APPEAL_CHAIN",
    )


def load(db, case):
    row = db.execute("select body,head from dossier where id=?", (case["id"],)).fetchone()
    if not row:
        return initial(case), []
    try:
        st = json.loads(row["body"])
        history = [
            json.loads(r[0])
            for r in db.execute("select body from event where id=? order by seq", (case["id"],))
        ]
        check_chain(st, history, row["head"])
        require(st["id"] == case["id"] and st["kind"] == case["kind"], 409, "APPEAL_CHAIN")
        return st, history
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        raise Problem(409, "APPEAL_CHAIN") from exc


def save(db, st, history, actor, action, info, bump=True):
    if bump:
        st["revision"] += 1
    cid = st["id"]
    event = dict(
        seq=len(history) + 1,
        revision=st["revision"],
        actor=actor,
        id=cid,
        at=utc(now()),
        action=action,
        info=info,
        prev=digest(history[-1]) if history else None,
        state=digest(st),
    )
    db.execute("insert into event values(?,?,?)", (cid, event["seq"], gate.encode(event)))
    db.execute("insert or replace into dossier values(?,?,?)", (cid, gate.encode(st), digest(event)))
    history.append(event)


def view(env, st, history):
    public = {k: v for k, v in st.items() if k not in ("meta", "stamp", "mapping")}
    return dict(
        **public,
        history=history[::-1],
        fingerprint=pin(env.appeal_key),
        receiver_fingerprint=pin(env.receiver_key),
    )


def invalidate(db, st, history, actor, why):
    if st["status"] not in ACTIVE:
        return
    if st["status"] == "UNCERTAIN":
        recover(db, st)
    st.update(
        status="CORRECTION" if st["receipt"] else "REVOKED",
        preview=False,
        expires_at=None,
        message="原授权已撤销。已提交材料须跟进更正。"
        if st["receipt"]
        else "材料依据已变更或授权已撤销，请重新生成。",
    )
    db.execute("delete from permit where id=?", (st["id"],))
    save(
        db,
        st,
        history,
        actor,
        "REVOKE",
        dict(reason=why, receipt=st["receipt"]["id"] if st["receipt"] else None),
    )


def current(st):
    if st["expires_at"] and datetime.fromisoformat(st["expires_at"]) <= now():
        raise Problem(409, "APPROVAL_EXPIRED")
    if st["meta"]:
        pack.require_current(st["meta"])


def artifact(db, ref, item):
    r = db.execute("select payload from artifact where ref=? and name=?", (ref, item["name"])).fetchone()
    require(
        r and len(r[0]) == item["bytes"] and sha256(r[0]).hexdigest() == item["sha256"], 409, "FILE_CHANGED"
    )
    return r[0]


def item(files, name):
    target = next((f for f in files if f["name"] == name), None)
    require(target, 404, "NO_FILE")
    return target


def submission(db, st, deep=False):
    meta = st["meta"]
    require(
        meta and meta["reference"] == st["reference"] and st["zip_sha256"] == meta["sha256"],
        409,
        "PACKAGE_INVALID",
    )
    raw = artifact(
        db, st["reference"], dict(name="submission.zip", bytes=meta["bytes"], sha256=meta["sha256"])
    )
    if deep:
        require(pack.verify(raw, meta["fingerprint"]) == meta, 409, "PACKAGE_INVALID")
        for row in st["files"]:
            artifact(db, st["reference"], row)
    return raw


def payload(db, st, name):
    row = item(st["deliver"], name)
    raw = submission(db, st)
    if name != "submission.zip":
        with ZipFile(BytesIO(raw)) as z:
            raw = z.read(name)
    require(len(raw) == row["bytes"] and sha256(raw).hexdigest() == row["sha256"], 409, "FILE_CHANGED")
    return raw


def prepare_build(env, b, rendered, revision):
    platform = b["platform"]
    policy = pack.profiles()[platform]
    issues = rendered["issues"]
    meta = None
    files = rendered["files"]
    ref = rendered["spec"]["reference"]
    archive = None
    if not policy["allowed"]:
        issues.append(policy["reason"])
    if not issues:
        try:
            archive, meta = pack.build(files, platform, ref, revision, env.appeal_key)
            require(pack.verify(archive, pin(env.appeal_key)) == meta, 409, "PACKAGE_INVALID")
        except Problem as e:
            if e.code != "ATTACHMENT_LIMIT":
                raise
            issues.append("附件超过平台上限，请改用紧凑版或转人工核查。")
    return dict(**rendered, archive=archive, meta=meta)


def build(db, st, b, result):
    ref = result["spec"]["reference"]
    data = result["files"]
    meta = result["meta"]
    files = [dict(name=n, bytes=len(raw), sha256=sha256(raw).hexdigest()) for n, raw in data.items()]
    db.executemany("insert into artifact values(?,?,?)", [(ref, n, raw) for n, raw in data.items()])
    if meta:
        db.execute("insert into artifact values(?,?,?)", (ref, "submission.zip", result["archive"]))
    st.update({k: result[k] for k in ("spec", "clips", "frames", "stamp", "mapping", "issues", "meta")})
    st.update(
        status="PREVIEW",
        reference=ref,
        platform=b["platform"],
        preview=True,
        files=files,
        deliver=meta["deliver"] if meta else [],
        zip_sha256=meta["sha256"] if meta else None,
        requester=None,
        approver=None,
        expires_at=None,
        receipt=None,
        reading=dict(answered=0, correct=0, gross=0, used=[]),
        message="已生成内部预览。请核对遮罩、取帧位置和材料清单。",
    )
    return dict(
        reference=ref,
        files=files,
        meta=meta,
        mapping=result["mapping"],
        spec=st["spec"],
        issues=st["issues"],
        stamp=st["stamp"],
        frames=st["frames"],
    )


def recover(db, st):
    row = db.execute("select packet from receipt where ref=?", (st["reference"],)).fetchone()
    require(row, 409, "RECEIPT_INVALID")
    try:
        packet = json.loads(row[0])
    except ValueError as exc:
        raise Problem(409, "RECEIPT_INVALID") from exc
    pack.verify_receipt(packet, st["meta"], st["receiver"], st["previous"])
    st.update(receipt=packet, status="SUBMITTED", message="已核对模拟平台回执。")
    return packet


def submit(env, db, st, scenario):
    submission(db, st, True)
    meta = st["meta"]
    # Check the exact items the mock recipient sees. Images do not stand for the whole archive.
    for f in st["deliver"]:
        payload(db, st, f["name"])
    if scenario == "REJECTED":
        st["message"] = "模拟平台拒收，未生成回执。请核对要求后重试或撤销。"
        return dict(outcome="REJECTED")
    require(
        not db.execute("select 1 from receipt where ref=?", (st["reference"],)).fetchone(), 409, "DUPLICATE"
    )
    packet = pack.receipt(meta, st["previous"], env.receiver_key)
    st["receiver"] = pin(env.receiver_key)
    pack.verify_receipt(packet, meta, st["receiver"], st["previous"])
    db.execute("insert into receipt values(?,?)", (st["reference"], gate.encode(packet)))
    if scenario == "LOST_ACK":
        st.update(status="UNCERTAIN", message="未收到响应，请按本次提交查回回执，不要重发。")
        return dict(outcome="UNCERTAIN")
    return dict(outcome="RECEIVED", receipt=recover(db, st))


STAGES = {
    "BUILD": ("DRAFT", "PREVIEW", "REVOKED"),
    "REQUEST": ("PREVIEW",),
    "APPROVE": ("PENDING",),
    "REJECT": ("PENDING",),
    "REVOKE": ("PENDING", "APPROVED", "SUBMITTED"),
    "SUBMIT": ("APPROVED",),
    "RECONCILE": ("UNCERTAIN",),
    "CORRECT": ("CORRECTION",),
}


def transition(env, db, st, history, b, actor, result=None):
    op = b["action"]
    require(st["status"] in STAGES[op], 409, "BAD_STAGE")
    if op == "REVOKE":
        invalidate(db, st, history, actor, "MANUAL")
        return
    info = {}
    if op == "BUILD":
        info = build(db, st, b, result)
    elif op == "REQUEST":
        require(st["meta"] and not st["issues"], 409, "MATERIAL_BLOCKED")
        submission(db, st, True)
        st.update(requester=actor, status="PENDING", message="已提交复核，请由另一位主管独立检查。")
        info = dict(sha256=st["zip_sha256"], platform=st["platform"])
    elif op in ("APPROVE", "REJECT"):
        require(actor != st["requester"], 403, "INDEPENDENT_APPROVAL")
        if op == "APPROVE":
            require(b["reviewed_sha256"] == st["zip_sha256"], 409, "REVIEW_REQUIRED")
            submission(db, st, True)
            expiry = min(now() + timedelta(minutes=15), datetime.fromisoformat(st["meta"]["expires_at"]))
            st.update(
                status="APPROVED",
                approver=actor,
                expires_at=utc(expiry),
                message="已批准本版模拟材料，限申请人领取和提交。",
            )
        else:
            st.update(status="PREVIEW", requester=None, message="已退回，请重新检查选帧与遮罩。")
        info = dict(
            sha256=st["zip_sha256"], expires_at=st["expires_at"], reviewed_sha256=b.get("reviewed_sha256")
        )
    elif op in ("SUBMIT", "RECONCILE"):
        require(actor == st["requester"], 403, "NOT_REQUESTER")
        info = submit(env, db, st, b["scenario"]) if op == "SUBMIT" else dict(receipt=recover(db, st))
    elif op == "CORRECT":
        original = recover(db, st)
        ack = pack.receipt(st["meta"], original["id"], env.receiver_key)
        pack.verify_receipt(ack, st["meta"], pin(env.receiver_key), original["id"])
        info = dict(receipt=original, withdrawal=ack)
        revision = st["revision"]
        case = {k: st[k] for k in ("id", "kind", "demo", "label")}
        st.clear()
        st.update(
            initial(case),
            revision=revision,
            previous=ack["id"],
            message="模拟撤回已确认。请重新生成材料并独立审批。",
        )
    save(db, st, history, actor, op, info)


def report(env, st, history):
    doc = dict(
        format=FORMAT,
        at=utc(now()),
        scope=gate.SCOPE,
        **FLAGS,
        state=st,
        events=history,
        head=digest(history[-1]) if history else None,
        receiver=pin(env.receiver_key),
        sender=pin(env.appeal_key),
    )
    validate_export(doc)
    return doc


def validate_export(doc):
    state = doc["state"]
    require(
        doc["format"] == FORMAT
        and tuple(doc["scope"]) == gate.SCOPE
        and all(obj[k] is v for obj in (doc, state) for k, v in FLAGS.items()),
        409,
        "SCOPE",
    )
    check_chain(state, doc["events"], doc["head"])
    meta = prior = None
    for event in doc["events"]:
        info = event["info"]
        if event["action"] == "BUILD":
            meta = info["meta"]
            if meta:
                require(
                    meta["fingerprint"] == doc["sender"]
                    and meta["reference"] == info["reference"]
                    and meta["revision"] == event["revision"],
                    409,
                    "PACKAGE_INVALID",
                )
        if event["action"] in ("SUBMIT", "RECONCILE", "CORRECT") and info.get("receipt"):
            pack.verify_receipt(info["receipt"], meta, doc["receiver"], prior)
            if event["action"] == "CORRECT":
                pack.verify_receipt(info["withdrawal"], meta, doc["receiver"], info["receipt"]["id"])
                prior = info["withdrawal"]["id"]
                meta = None
    require(state["meta"] == meta and state["previous"] == prior, 409, "APPEAL_CHAIN")
    if state["receipt"]:
        pack.verify_receipt(state["receipt"], meta, doc["receiver"], prior)

"""Versioned original-frame review in the isolated, synthetic inspection lab."""

import base64
import json
from collections import Counter
from hashlib import sha256
from io import BytesIO
from math import isfinite
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi import Request
from fastapi.responses import Response
from PIL import Image
from psycopg.types.json import Jsonb

from core import audit
from core.common import Problem, digest, require, utc
from core.evidence.register import uuid_text
from core.identity import scopes
from phase3.access import scope
from phase3.labels_data import CLASSES, GUIDE, Transform, annotation, partition, to_yolo

SHOP = "SHOP-A"
SKU = "SIM-CITRUS"
STAFF = ("REVIEWER", "SUPERVISOR")
LEAD = ("SUPERVISOR",)
ROOT = "/v3/labels"
REVIEW = ("REVIEWER",)


def hash_bytes(raw):
    return sha256(raw).hexdigest()


def reason(b):
    s = b.get("reason")
    require(
        isinstance(s, str) and 1 <= len(s.strip()) <= 160 and all(ord(ch) >= 32 for ch in s), 422, "REASON"
    )
    return s.strip()


def station(c, frame, lock=False):
    meta = frame["metadata"]
    p = c.execute(
        "select revision,enabled from p3_label_policy where station=%s and sku=%s"
        + (" for update" if lock else ""),
        (meta["station"], meta["sku"]),
    ).fetchone()
    return dict(revision=p["revision"], enabled=p["enabled"]) if p else dict(enabled=False, revision=0)


def run_action(c, x, idem, key, body, action):
    # Serialize mutations against snapshot generation only in this small, single-shop lab.
    c.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))", ("labels:" + x.tenant + SHOP,))
    try:
        fingerprint = digest([key, body])
    except (ValueError, OverflowError) as exc:
        raise Problem(422, "BAD_LABEL_JSON") from exc
    previous = c.execute(
        "select request_hash,response from p3_label_op where actor_id=%s and idem=%s", (x.actor, idem)
    ).fetchone()
    if previous:
        require(previous["request_hash"] == fingerprint, 409, "IDEMPOTENCY_REUSE")
        return previous["response"]
    result = action()
    c.execute(
        "insert into p3_label_op values (%s,%s,%s,%s,%s,%s)",
        (x.tenant, SHOP, x.actor, idem, fingerprint, Jsonb(result)),
    )
    audit.append(c, x, "P3_LABEL_EDIT", key, dict(request_hash=fingerprint, result_hash=digest(result)))
    return result


def seed(c, x):
    from phase3.quality import demo_photo

    c.execute(
        "insert into p3_label_policy values (%s,%s,'RC-02',%s,true,1) on conflict do nothing",
        (x.tenant, SHOP, SKU),
    )
    for n in range(1, 13):
        raw = demo_photo(n)
        with Image.open(BytesIO(raw)) as im:
            w, h = im.size
            preview = im.convert("L").resize((64, 64))
            near = hash_bytes(bytes(k >> 3 for k in preview.tobytes()))
        tr = Transform(w, h)
        key = f"A{n:02d}"
        meta = dict(
            sku=SKU,
            station="RC-02" if n < 11 else "NEW",
            day=n,
            order="ORD-" + key,
            physical="FRUIT-" + key,
            batch=f"B{(n + 1) // 2:02d}",
            video="SIM-" + key,
            near=near,
            width=w,
            height=h,
            transform=tr.spec,
            orientation="UPRIGHT",
            guide=GUIDE,
            rights="SIM-LICENSE-1" if n < 12 else "NOT_GRANTED",
            sample=["分歧复查", "低置信抽查", "新批次", "补光变化", "误检复查", "随机基线"][(n - 1) % 6],
            lighting="侧光" if n in (4, 10) else "均匀光",
        )
        c.execute(
            """insert into p3_label_frame(tenant_id,shop_id,asset_id,source_version,source_hash,
           original_jpeg,transform_id,metadata,authorized) values(%s,%s,%s,1,%s,%s,%s,%s,%s) on conflict do nothing""",
            (x.tenant, SHOP, key, hash_bytes(raw), raw, tr.key, Jsonb(meta), n < 12),
        )
    return {"count": 12}


def frame_row(c, aid, lock=False):
    row = c.execute(
        "select * from p3_label_frame where asset_id=%s" + (" for update" if lock else ""), (aid,)
    ).fetchone()
    require(row, 404, "NO_FRAME")
    require(row["authorized"], 403, "NO_RIGHT")
    require(hash_bytes(bytes(row["original_jpeg"])) == row["source_hash"], 409, "ORIGINAL_CHANGED")
    return row


def version(frame, b):
    require(type(b.get("revision")) is int, 422, "REVISION")
    require(frame["revision"] == b["revision"], 409, "LABEL_CHANGED")


def history(c, aid):
    events = []
    for e in c.execute(
        """select * from p3_label_edit where asset_id=%s order by revision""", (aid,)
    ).fetchall():
        require(e["annotation_hash"] == digest(e["annotation"]), 409, "EDIT_CHANGED")
        events.append(
            dict(
                e["annotation"],
                revision=e["revision"],
                actor=e["actor_id"],
                at=utc(e["recorded_at"]),
                hash=e["annotation_hash"],
            )
        )
    return events


def latest(c, aid):
    events = history(c, aid)
    require(events, 409, "MISSING_REVIEW")
    return events[-1]


def trial(c, rows):
    # Do not expose preliminary votes, withdrawn assets or identities in summary statistics.
    times: list[int] = []
    corrected = exposed = missed = audited = 0
    for row in rows:
        if row["state"] != "APPROVED" or not row["authorized"]:
            continue
        cycle = []
        for event in reversed(history(c, row["asset_id"])):
            if event["action"] == "REOPEN":
                break
            cycle.append(event)
        for e in cycle:
            if e.get("elapsed_ms") is not None:
                times.append(e["elapsed_ms"])
        proposal = next((e["proposal"] for e in cycle if e["proposal"]), None)
        if not proposal:
            continue
        exposed += 1
        final = cycle[0]["boxes"]
        shown = proposal["boxes"]
        corrected += int(not same_review(dict(negative=False, boxes=shown), final, False))
        if not shown:
            audited += 1
            missed += int(bool(final))
    return dict(
        exposed=exposed,
        corrected=corrected,
        audited_empty=audited,
        missed=missed,
        withdrawn=sum(r["state"] == "WITHDRAWN" for r in rows),
        timed_edits=len(times),
        mean_ms=round(sum(times) / len(times)) if times else None,
    )


def index(c, lead):
    rows = []
    for row in c.execute(
        "select asset_id,revision,state,metadata,authorized from p3_label_frame order by asset_id"
    ).fetchall():
        meta = row.pop("metadata")
        rows.append(dict(row, sample=meta["sample"], batch=meta["batch"], station=meta["station"]))
    snapshots = []
    if lead:
        for r in c.execute("select * from p3_label_dataset order by created_at desc limit 10").fetchall():
            snapshots.append(
                dict(
                    dataset_id=str(r["dataset_id"]),
                    at=utc(r["created_at"]),
                    dataset_hash=r["dataset_hash"],
                    counts=r["manifest"]["counts"],
                    valid=current(c, r["manifest"]),
                )
            )
    return dict(
        images=rows,
        datasets=snapshots,
        classes=CLASSES,
        guide=GUIDE,
        simulated=True,
        trial=trial(c, rows) if lead else None,
    )


def contributors(c, aid, edits):
    # A reviewer who has already seen a model overlay in the current cycle
    # cannot later act as that image's independent reviewer.
    prior = set()
    since = 0
    for e in reversed(edits):
        if e["action"] == "REOPEN":
            since = e["revision"]
            break
        prior.add(e["actor"])
    prior.update(
        row["actor_id"]
        for row in c.execute(
            "select distinct actor_id from p3_label_hints where asset_id=%s and revision>=%s", (aid, since)
        ).fetchall()
    )
    return prior


def detail(c, x, aid, lead):
    row = frame_row(c, aid)
    state = row["state"]
    # Until the independent review is complete, never return the first person's
    # boxes or their proposal to another reviewer.
    edits = history(c, aid)
    owner = bool(edits and edits[-1]["actor"] == x.actor)
    prior = contributors(c, aid, edits)
    eligible = x.actor not in prior
    if not lead:
        edits = [e for e in edits if e["actor"] == x.actor]
    audit.append(c, x, "P3_LABEL_READ", aid, dict(revision=row["revision"]))
    return dict(
        row["metadata"],
        asset_id=aid,
        source_version=row["source_version"],
        source_hash=row["source_hash"],
        transform_id=row["transform_id"],
        revision=row["revision"],
        state=state,
        policy=station(c, row),
        history=edits,
        can_first=not prior or x.actor in prior,
        can_second=eligible and not owner,
        image="data:image/jpeg;base64," + base64.b64encode(bytes(row["original_jpeg"])).decode("ascii"),
    )


def hints(c, x, aid, b):
    from phase3 import quality

    row = frame_row(c, aid, True)
    version(row, b)
    policy = station(c, row, True)
    meta = row["metadata"]
    require(
        row["state"] == "OPEN" and meta["sku"] == SKU and meta["guide"] == GUIDE and policy["enabled"],
        409,
        "LAYER_OFF",
    )
    participants = contributors(c, aid, history(c, aid))
    require(not participants or x.actor in participants, 409, "FIRST_REVIEW_ASSIGNED")
    try:
        items = []
        if quality.CLASSES != CLASSES or digest(meta["transform"]) != row["transform_id"]:
            raise ValueError("class dictionary or coordinate program changed")
        for raw in quality.predict(bytes(row["original_jpeg"])):
            box = annotation(
                dict(class_id=raw["class_id"], bbox=raw["bbox"]), meta["width"], meta["height"]
            )
            confidence = float(raw["confidence"])
            if not isfinite(confidence) or not 0 <= confidence <= 1 or box["class_id"] == 5:
                raise ValueError("bad output")
            items.append(dict(box, confidence=confidence))
        result = dict(
            boxes=items,
            model_version=quality.MODEL_VERSION,
            guide=GUIDE,
            policy=policy["revision"],
            asset_id=aid,
            source_hash=row["source_hash"],
            transform_id=row["transform_id"],
        )
    except Exception as exc:
        raise Problem(503, "MODEL_UNAVAILABLE_MANUAL") from exc
    hid = digest(result)
    c.execute(
        """insert into p3_label_hints values (%s,%s,%s,%s,%s,%s,%s) on conflict do nothing""",
        (x.tenant, SHOP, aid, x.actor, row["revision"], Jsonb(result), hid),
    )
    return dict(result, hint_id=hid)


def same_review(first, boxes, negative):
    def key(box):
        return (box["class_id"], *box["bbox"])

    # Conservative: even a one-pixel discrepancy goes to quality control.
    return first["negative"] == negative and sorted(map(key, first["boxes"])) == sorted(map(key, boxes))


def revise(c, x, aid, b, lead):
    row = frame_row(c, aid, True)
    version(row, b)
    meta = row["metadata"]
    before = row["state"]
    action = b.get("action")
    note = reason(b)
    proposal = None
    boxes = []
    whole = negative = False
    if action == "WITHDRAW":
        require(lead, 403, "SUPERVISOR_ONLY")
        after = "WITHDRAWN"
    elif action == "REOPEN":
        require(lead and before in ("APPROVED", "HELD", "DISPUTED"), 409, "CANNOT_REOPEN")
        after = "OPEN"
    else:
        require(
            type(b.get("source_version")) is int
            and all(
                b.get(k) == row[k] for k in ("asset_id", "source_version", "source_hash", "transform_id")
            ),
            409,
            "SOURCE_CHANGED",
        )
        require(isinstance(b.get("boxes"), list) and len(b["boxes"]) <= 50, 422, "LABELS")
        boxes = [annotation(k, meta["width"], meta["height"]) for k in b["boxes"]]
        require(len({digest(k) for k in boxes}) == len(boxes), 422, "DUPLICATE_BOX")
        for box in boxes:
            to_yolo(box, meta["width"], meta["height"])
        negative, whole = b.get("negative"), b.get("whole")
        require(
            type(negative) is bool and type(whole) is bool and (not negative or (not boxes and whole)),
            422,
            "NEGATIVE_NEEDS_FULL_REVIEW",
        )
        complete = whole and bool(negative or boxes)
        unknown = any(box["class_id"] == 5 for box in boxes)
        if action == "RESOLVE":
            require(lead and before == "DISPUTED" and complete, 409, "NO_DISPUTE")
            require(all(e["actor"] != x.actor for e in history(c, aid)[-2:]), 403, "INDEPENDENT_QC")
            after = "HELD" if unknown else "APPROVED"
        elif action == "SUBMIT" and before == "OPEN":
            participants = contributors(c, aid, history(c, aid))
            require(not participants or x.actor in participants, 409, "FIRST_REVIEW_ASSIGNED")
            after = "SECOND" if complete else "OPEN"
            visible = c.execute(
                """select hints,hint_id from p3_label_hints
            where asset_id=%s and actor_id=%s and revision=%s""",
                (aid, x.actor, row["revision"]),
            ).fetchall()
            if visible:
                proposed = next((i for i in visible if i["hint_id"] == b.get("hint_id")), visible[-1])
                require(not b.get("hint_id") or proposed["hint_id"] == b["hint_id"], 409, "HINT_CHANGED")
                require(
                    not b.get("hint_id") or proposed["hints"]["policy"] == station(c, row)["revision"],
                    409,
                    "LAYER_OFF",
                )
                proposal = proposed["hints"]
                require(digest(proposal) == proposed["hint_id"], 409, "HINT_CHANGED")
            elif b.get("hint_id"):
                raise Problem(409, "HINT_CHANGED")
        elif action == "SUBMIT" and before == "SECOND":
            edits = history(c, aid)
            # Exclude only authors who influenced this cycle, not earlier closed rounds.
            participants = contributors(c, aid, edits)
            require(x.actor not in participants, 403, "INDEPENDENT_REVIEW")
            require(complete, 422, "SECOND_REVIEW_INCOMPLETE")
            after = (
                ("HELD" if unknown else "APPROVED")
                if same_review(edits[-1], boxes, negative)
                else "DISPUTED"
            )
        else:
            raise Problem(409, "REVIEW_STATE")
    rev = row["revision"] + 1
    elapsed = b.get("elapsed_ms")
    require(elapsed is None or (type(elapsed) is int and 0 <= elapsed <= 86400000), 422, "REVIEW_DURATION")
    entry = dict(
        elapsed_ms=elapsed,
        asset_id=aid,
        source_hash=row["source_hash"],
        source_version=row["source_version"],
        transform_id=row["transform_id"],
        before=before,
        state=after,
        guide=GUIDE,
        proposal=proposal,
        boxes=boxes,
        negative=negative,
        whole=whole,
        action=action,
        reason=note,
    )
    c.execute(
        """insert into p3_label_edit(tenant_id,shop_id,asset_id,revision,actor_id,annotation,annotation_hash)
     values (%s,%s,%s,%s,%s,%s,%s)""",
        (x.tenant, SHOP, aid, rev, x.actor, Jsonb(entry), digest(entry)),
    )
    c.execute(
        """update p3_label_frame set revision=%s,state=%s,authorized=%s where asset_id=%s""",
        (rev, after, after != "WITHDRAWN", aid),
    )
    return dict(asset_id=aid, revision=rev, state=after)


def apply_policy(c, b):
    require(
        b.get("sku") == SKU and b.get("station") == "RC-02" and type(b.get("enabled")) is bool,
        422,
        "STATION",
    )
    reason(b)
    row = c.execute(
        "select * from p3_label_policy where sku=%s and station=%s for update", (SKU, b["station"])
    ).fetchone()
    require(row, 404, "NO_POLICY")
    version(row, b)
    return c.execute(
        "update p3_label_policy set revision=revision+1,enabled=%s where sku=%s and station=%s returning enabled,revision",
        (b["enabled"], SKU, b["station"]),
    ).fetchone()


def current(c, manifest):
    versions = {
        r["asset_id"]: r
        for r in c.execute("select asset_id,state,revision from p3_label_frame where authorized").fetchall()
    }
    return all(
        (v := versions.get(row["asset_id"]))
        and v["state"] == "APPROVED"
        and v["revision"] == row["revision"]
        for row in manifest["items"]
    )


def label_content(entry, w, h):
    boxes = entry["boxes"]
    require(entry["negative"] or boxes, 409, "EMPTY_LABEL")
    return "".join(to_yolo(k, w, h) + "\n" for k in boxes).encode("ascii")


def freeze(c, x):
    rows = c.execute("select * from p3_label_frame order by asset_id for update").fetchall()
    by_id = {r["asset_id"]: r for r in rows}
    split = partition(
        [
            dict(
                r["metadata"],
                asset_id=r["asset_id"],
                source_hash=r["source_hash"],
                authorized=r["authorized"],
                approved=r["state"] == "APPROVED",
            )
            for r in rows
        ]
    )
    items = []
    stations: Counter[str] = Counter()
    counts: dict = {k: len(split[k]) for k in ("train", "valid", "test")}
    for section in counts:
        for aid in split[section]:
            row = by_id[aid]
            meta = row["metadata"]
            latest_edit = latest(c, aid)
            require(
                latest_edit["state"] == "APPROVED"
                and latest_edit["revision"] == row["revision"]
                and latest_edit["source_hash"]
                == hash_bytes(bytes(row["original_jpeg"]))
                == row["source_hash"]
                and latest_edit["transform_id"] == row["transform_id"] == digest(meta["transform"]),
                409,
                "FILE_CHANGED",
            )
            label = label_content(latest_edit, meta["width"], meta["height"])
            stations[meta["station"]] += 1
            items.append(
                dict(
                    asset_id=aid,
                    negative=latest_edit["negative"],
                    revision=row["revision"],
                    source_hash=row["source_hash"],
                    source_version=row["source_version"],
                    edit_hash=latest_edit["hash"],
                    image=f"images/{section}/{aid}.jpg",
                    label=f"labels/{section}/{aid}.txt",
                    label_hash=hash_bytes(label),
                    rights=meta["rights"],
                    order=meta["order"],
                    physical=meta["physical"],
                    batch=meta["batch"],
                    video=meta["video"],
                    near=meta["near"],
                    station=meta["station"],
                    day=meta["day"],
                    width=meta["width"],
                    height=meta["height"],
                    transform=meta["transform"],
                )
            )
    require(items, 409, "NO_APPROVED_LABEL")
    dataset_id = str(uuid4())
    counts.update(negative=sum(row["negative"] for row in items), total=len(items))
    manifest = dict(
        dataset_id=dataset_id,
        simulated=True,
        created_by=x.actor,
        classes=CLASSES,
        guide=GUIDE,
        sku=SKU,
        stations=dict(stations),
        split=split,
        items=items,
        counts=counts,
        augmentation="none",
        training_eligible=all(counts[k] for k in ("train", "valid", "test")),
    )
    signature = digest(manifest)
    c.execute(
        "insert into p3_label_dataset(tenant_id,shop_id,dataset_id,dataset_hash,manifest) values (%s,%s,%s,%s,%s)",
        (x.tenant, SHOP, dataset_id, signature, Jsonb(manifest)),
    )
    return dict(dataset_id=dataset_id, dataset_hash=signature, counts=counts)


def archive(c, x, sid):
    c.execute("select pg_advisory_xact_lock_shared(hashtextextended(%s,0))", ("labels:" + x.tenant + SHOP,))
    version_row = c.execute(
        "select * from p3_label_dataset where dataset_id=%s", (uuid_text(sid),)
    ).fetchone()
    require(version_row, 404, "NO_DATASET")
    doc = version_row["manifest"]
    require(digest(doc) == version_row["dataset_hash"] and current(c, doc), 409, "SNAPSHOT_INVALIDATED")
    out = BytesIO()
    with ZipFile(out, "w", ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(doc, ensure_ascii=False, indent=2))
        z.writestr("classes.txt", "\n".join(doc["classes"]) + "\n")
        # JSON is valid YAML; both tools and auditors can parse the same map.
        z.writestr(
            "data.yaml",
            json.dumps(
                dict(train="images/train", val="images/valid", test="images/test", names=doc["classes"]),
                ensure_ascii=False,
            ),
        )
        for section in ("train", "valid", "test"):
            for folder in ("images", "labels"):
                z.mkdir(f"{folder}/{section}/")
        for row in doc["items"]:
            aid = row["asset_id"]
            frame = frame_row(c, aid)
            entry = latest(c, aid)
            labels = label_content(entry, row["width"], row["height"])
            require(
                frame["source_hash"] == row["source_hash"]
                and entry["hash"] == row["edit_hash"]
                and hash_bytes(labels) == row["label_hash"],
                409,
                "ARTIFACT_CHANGED",
            )
            z.writestr(row["label"], labels)
            z.writestr(row["image"], bytes(frame["original_jpeg"]))
    audit.append(c, x, "P3_LABEL_EXPORT", sid, dict(dataset_hash=version_row["dataset_hash"]))
    return Response(
        out.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="sim-labels-{sid}.zip"'},
    )


def supervisor(c, x):
    return any(
        r["role_code"] == "SUPERVISOR" and r["shop_id"] == SHOP and r["warehouse_id"] == "WH1"
        for r in scopes(c, x, STAFF)
    )


def install(env):
    app = env.app

    @app.get(ROOT)
    def list_frames(request: Request):
        with scope(env, request, STAFF) as (c, x, _):
            return index(c, supervisor(c, x))

    @app.post(ROOT + "/samples")
    def load_frames(request: Request, body: dict):
        with scope(env, request, LEAD, write=True) as (c, x, idem):
            return run_action(c, x, idem, "samples", body, lambda: seed(c, x))

    @app.post(ROOT + "/policy")
    def toggle(request: Request, body: dict):
        with scope(env, request, LEAD, write=True) as (c, x, idem):
            return run_action(c, x, idem, "policy", body, lambda: apply_policy(c, body))

    @app.post(ROOT + "/snapshots")
    def snapshot(request: Request, body: dict):
        with scope(env, request, LEAD, write=True) as (c, x, idem):
            return run_action(c, x, idem, "snapshots", body, lambda: freeze(c, x))

    @app.get(ROOT + "/snapshots/{sid}.zip")
    def download(request: Request, sid: str):
        with scope(env, request, LEAD) as (c, x, _):
            return archive(c, x, sid)

    @app.get(ROOT + "/{aid}")
    def read(request: Request, aid: str):
        with scope(env, request, STAFF) as (c, x, _):
            return detail(c, x, aid, supervisor(c, x))

    @app.post(ROOT + "/{aid}/hints")
    def predict(request: Request, aid: str, body: dict):
        with scope(env, request, REVIEW, write=True) as (c, x, idem):
            row = frame_row(c, aid)
            version(row, body)
            require(row["state"] == "OPEN" and station(c, row)["enabled"], 409, "LAYER_OFF")
            out = run_action(c, x, idem, aid + "/hints", body, lambda: hints(c, x, aid, body))
            row = frame_row(c, aid)
            version(row, body)
            require(out["policy"] == station(c, row)["revision"], 409, "LAYER_OFF")
            return out

    @app.post(ROOT + "/{aid}/corrections")
    def correct(request: Request, aid: str, body: dict):
        lead = body.get("action") in ("RESOLVE", "REOPEN")
        require(body.get("action") in ("RESOLVE", "REOPEN", "SUBMIT"), 422, "ACTION")
        with scope(env, request, LEAD if lead else REVIEW, write=True) as (c, x, idem):
            return run_action(c, x, idem, aid + "/corrections", body, lambda: revise(c, x, aid, body, lead))

    @app.post(ROOT + "/{aid}/withdraw")
    def withdraw(request: Request, aid: str, body: dict):
        with scope(env, request, LEAD, write=True) as (c, x, idem):
            return run_action(
                c,
                x,
                idem,
                aid + "/withdraw",
                body,
                lambda: revise(c, x, aid, dict(body, action="WITHDRAW"), True),
            )

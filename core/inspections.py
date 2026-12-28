from uuid import uuid4

from psycopg.types.json import Jsonb

from core import cases
from core.common import now, require, utc
from core.evidence.register import record
from core.rules.evaluate import evaluate


def submit(c, x, b, st):
    rid = b["_target"]
    eid = b["evidence_id"]
    e = record(c, eid, True)
    r = cases.case(c, rid, cases.shops(c, x, ["RECEIVER"]))
    cases.current(r, b)
    require(
        r["status"] in ("IN_REVIEW", "NEED_INFO")
        and e["return_id"] == rid
        and e["station_id"] == st["station_id"],
        409,
        "NOT_INSPECTABLE",
    )
    held = c.execute(
        """select * from intake where intake_id=%s and return_id=%s and evidence_id=%s and mapping_version=%s and voided_at is null for update""",
        (b["intake_id"], rid, eid, e["mapping_version"]),
    ).fetchone()
    require(held and e["manifest"]["purpose"] == "RETURN", 409, "WRONG_INTAKE")
    require(e["manifest"]["weight"]["weight_version"] == b["weight_version"], 409, "WEIGHT_CHANGED")
    assets = {a["asset_id"]: a for a in e["manifest"]["assets"]}
    require(
        b["asset_ids"]
        and set(b["asset_ids"]) <= assets.keys()
        and len(set(b["asset_ids"])) == len(b["asset_ids"]),
        409,
        "FOREIGN_ASSET",
    )
    previous = c.execute(
        "select * from inspection where intake_id=%s order by input_version desc limit 1 for update",
        (b["intake_id"],),
    ).fetchone()
    require(b["input_version"] == (previous["input_version"] + 1 if previous else 1), 409, "INPUT_VERSION")
    if previous:
        # A disputed observation must be verified again against the replacement.
        c.execute(
            """update case_fact set valid=false,void_at=clock_timestamp()
            where return_id=%s and void_at is null and code in ('T01','S01')
            and (body->'evidence_ids') ? %s""",
            (rid, eid),
        )
        c.execute(
            "update inspection set status='SUPERSEDED' where inspect_id=%s", (previous["inspect_id"],)
        )
    flags = []
    selected = {assets[a]["role"] for a in b["asset_ids"]}
    if e["completeness"] != "COMPLETE" or not {"FRAME", "VIDEO", "RETURN_OPEN", "SEAL"} <= selected:
        flags.append("MISSING_MEDIA")
    if b["scope"] != "FULL":
        flags.append("SCOPE")
    if b["observed_tracking"] and b["observed_tracking"] not in r["expected_tracking"]:
        flags.append("TRACKING_REVIEW")
    if not b["observed_tracking"]:
        flags.append("UNREADABLE")
    stamp = now()
    r = cases.move(c, r, "IN_REVIEW")
    result = dict(
        inspect_id=str(uuid4()),
        return_id=rid,
        input_version=b["input_version"],
        status="MANUAL",
        accepted_at=utc(stamp),
        deadline_at=None,
        ocr_tracking_no=None,
        ocr_seal_code=None,
        tracking_matched=None,
        clip_similarity_shipment=None,
        clip_similarity_batch_sample=None,
        yolo_defects=None,
        alert_flags=flags,
        model_version=None,
        source_asset_id=None,
        revision=b["input_version"],
        case_version=r["version"],
        space_id=None,
        batch_sample_count=None,
    )
    c.execute(
        "insert into inspection values(%s,%s,%s,%s,%s,%s,%s,%s,%s,'MANUAL',%s,%s,%s)",
        (
            x.tenant,
            result["inspect_id"],
            rid,
            b["intake_id"],
            eid,
            b["input_version"],
            b["weight_version"],
            result["revision"],
            Jsonb(dict(b, operator=x.actor)),
            stamp,
            previous["inspect_id"] if previous else None,
            Jsonb(result),
        ),
    )
    evaluate(c, r)
    return cases.event(result, "INSPECTED", r)


def read(c, x, iid):
    rights = cases.shops(c, x, ["REVIEWER", "SUPERVISOR", "RECEIVER"])
    a = c.execute("select * from inspection where inspect_id=%s", (iid,)).fetchone()
    require(a, 404, "NOT_VISIBLE")
    cases.case(c, a["return_id"], rights, False)
    return dict(a["result"], status=a["status"])

from datetime import datetime
from uuid import uuid4

from psycopg.types.json import Jsonb

from core.cases import material
from core.common import digest, require, utc, validate
from core.rules.weight import compare


def band(points, blocks, can_wait):
    score = max(0, min(100, points))
    if blocks or score >= 60 and not can_wait:
        return score, "MANUAL_REVIEW"
    return score, "AUTO_APPROVE" if score < 25 else ("INSPECT_FIRST" if score >= 60 else "MANUAL_REVIEW")


def snapshot(c, r):
    rid = r["return_id"]
    # PostgreSQL timestamps the confirmations. Use the same clock, after the
    # case lock, so a fresh confirmation cannot fall beyond its own snapshot.
    cutoff = c.execute("select clock_timestamp() as cutoff").fetchone()["cutoff"]
    policies = c.execute(
        """select * from policy where kind='RISK' and active_from<=%s and (active_to is null or active_to>%s) order by active_from desc""",
        (cutoff, cutoff),
    ).fetchall()
    policy = policies[0] if len(policies) == 1 else None
    if not policy:
        return None
    config = policy["body"]
    materials = material(c, r)
    checks = c.execute(
        """select s.* from inspection s join intake i using(tenant_id,intake_id,return_id,evidence_id)
    where s.return_id=%s and s.status='MANUAL' and i.voided_at is null order by s.inspect_id""",
        (rid,),
    ).fetchall()
    facts = c.execute(
        """select * from case_fact where return_id=%s and valid and confirmed_by is not null and confirmed_at<=%s
     and code<>'ALLOCATION' order by fact_id""",
        (rid, cutoff),
    ).fetchall()
    active = [m for m in materials if m["intake_id"]]
    sources = [m for m in materials if m["manifest"]["purpose"] == "SHIPMENT" and not m["parent_id"]]
    missing = set()
    if not r["deadline_at"]:
        missing.add("DEADLINE")
    if not sources:
        missing.add("SHIPMENT")
    if len(sources) > 1:
        missing.add("MULTIPLE_SOURCES")
    is_return = r["kind"] == "RETURN_REFUND"
    if is_return and not active and checks:
        missing.add("INTAKE")
    if is_return and active and (not checks or len(checks) != len(active)):
        missing.add("INSPECTION")
    if is_return and len(active) > 1:
        missing.add("MULTIPLE_PARCELS")
    for m in materials:
        missing.update(m["missing_items"])
        if m["integrity"] != "VERIFIED":
            missing.add("UNVERIFIED")
        if m["binding_status"] != "BOUND":
            missing.add("IDENTITY")
    ids = [m["evidence_id"] for m in materials]
    if c.execute(
        """select 1 from binding_task where evidence_id=any(%s::uuid[]) and status='PENDING'""", (ids,)
    ).fetchone():
        missing.add("MAPPING_PENDING")
    if c.execute(
        "select 1 from hold where evidence_id=any(%s::uuid[]) and released_at is null", (ids,)
    ).fetchone():
        missing.add("FROZEN")
    for item in checks:
        missing.update(item["result"]["alert_flags"])

    def record(m):
        w = m["manifest"]["weight"]
        return dict(
            id=str(m["evidence_id"]),
            mapping=m["mapping_version"],
            version=m["version"],
            manifest=m["manifest_sha256"],
            verified=m["integrity"],
            weight_version=w["weight_version"],
            net=w["net_weight_g"],
            clock=m["manifest"]["clock_status"],
            weighed_at=w["weighed_at"],
            ice=w["has_ice_pack"],
        )

    def one(group):
        return record(group[0]) if len(group) == 1 else {}

    outbound = one(sources)
    returned = one(active)
    info = c.execute(
        """select p.category,p.qty,coalesce(l.qty,0) as requested,p.package_id
    from parcel_line p left join return_line l on p.package_line_id=l.package_line_id and l.return_id=%s
    where p.order_id=%s and p.active and p.package_id in (select pl.package_id from return_line rl join parcel_line pl using(tenant_id,package_line_id) where rl.return_id=%s)
    order by p.package_line_id""",
        (rid, r["order_id"], rid),
    ).fetchall()
    scope = (
        "REFUND_ONLY" if not is_return else checks[0]["body"]["scope"] if len(checks) == 1 else "UNKNOWN"
    )
    if scope == "FULL" and (
        not info
        or any(i["qty"] != i["requested"] for i in info)
        or len({i["package_id"] for i in info}) != 1
    ):
        scope = "PARTIAL"
    if is_return and active and scope != "FULL":
        missing.add("SCOPE")
    categories = {i["category"] for i in info}
    hours = None
    if outbound.get("weighed_at") and returned.get("weighed_at"):
        hours = (
            datetime.fromisoformat(returned["weighed_at"]) - datetime.fromisoformat(outbound["weighed_at"])
        ).total_seconds() / 3600
    valid_clock = outbound.get("clock") == returned.get("clock") == "SYNCED"
    rules = config.get("weight_groups", [config.get("weight_rule", {})])
    temp = config.get("recorded_temp_by_package", {}).get(sources[0]["package_id"]) if sources else None
    comparison = compare(
        outbound=outbound.get("net"),
        returned=returned.get("net"),
        hours=hours,
        category=next(iter(categories)) if len(categories) == 1 else None,
        band=temp,
        ice=outbound.get("ice"),
        scope=scope,
        clock=valid_clock,
        complete=not missing,
        rules=[g for g in rules if g and policy["approval_ref"]],
    )
    if is_return and active and comparison["outcome"] != "CHECKED":
        missing.add("WEIGHT_UNAVAILABLE")
    if not policy["approval_ref"] or not config.get("production_enabled"):
        missing.add("POLICY_UNAPPROVED")
    snap = dict(
        order=r["order_id"],
        case=rid,
        version=r["version"],
        round=r["round_no"],
        tracking=r["expected_tracking"],
        deadline=utc(r["deadline_at"]) if r["deadline_at"] else None,
        materials=[record(m) for m in materials],
        inspections=[
            dict(
                id=str(i["inspect_id"]), revision=i["revision"], intake=str(i["intake_id"]), body=i["body"]
            )
            for i in checks
        ],
        facts=[
            dict(
                id=str(a["fact_id"]),
                code=a["code"],
                ref=a["source_ref"],
                body=a["body"],
                confirmed_by=a["confirmed_by"],
            )
            for a in facts
        ],
        policy=policy["policy_id"],
        rules=config,
        approved=policy["approval_ref"],
        revision=policy["revision"],
        missing=sorted(missing),
        comparison=comparison,
        scope=scope,
        temp=temp,
        hours=hours,
        lines=info,
        stage="AFTER_INSPECTION" if checks else "ARRIVAL" if active else "APPLICATION",
    )
    return snap, cutoff


def evaluate(c, r):
    rid = r["return_id"]
    data = snapshot(c, r)
    if data is None:
        c.execute("update return_case set latest_eval_id=null where return_id=%s", (rid,))
        return dict(r, latest_eval_id=None)
    snap, cutoff = data
    w = snap["comparison"]
    hits = []
    checks = []
    checks.append(dict(code="W01", outcome=w["outcome"], reason=w["reason"]))
    if w["points"]:
        hits.append(dict(rule_code="W01", reason=w["reason"], score_delta=25))
    for code, amount, label in [
        ("T01", 40, "退件号不符"),
        ("S01", 30, "封签矛盾"),
        ("C01", 35, "缺少整组包裹"),
    ]:
        hit = any(f["code"] == code for f in snap["facts"])
        checks.append(
            dict(
                code=code,
                outcome="CHECKED" if hit else "NOT_APPLICABLE",
                reason="经双人核实" + label if hit else "没有有效双人确认事实",
            )
        )
        if hit:
            hits.append(dict(rule_code=code, reason=label, score_delta=amount))
    checks.append(dict(code="G01", outcome="NOT_APPLICABLE", reason="一期未启用关联分析"))
    blocks = list(snap["missing"])
    if any(f["code"] == "T01" for f in snap["facts"]):
        blocks.append("IDENTITY_CONFLICT")
    if r["deadline_at"] and r["deadline_at"] <= cutoff:
        blocks.append("OVERDUE")
    cfg = snap["rules"]
    score, decision = band(
        sum(a["score_delta"] for a in hits),
        blocks,
        r["status"] == "WAIT_RETURN" and r["kind"] == "RETURN_REFUND" and snap["stage"] == "APPLICATION",
    )
    if r["kind"] == "RETURN_REFUND" and snap["stage"] == "APPLICATION" and decision == "AUTO_APPROVE":
        decision = "MANUAL_REVIEW"
        blocks.append("INTAKE")
    if decision not in cfg.get("allowed_actions", []):
        decision = "MANUAL_REVIEW"
    snap.update(blocks=blocks)
    sha = digest(snap)
    result = dict(
        eval_id=str(uuid4()),
        return_id=rid,
        order_id=r["order_id"],
        stage=snap["stage"],
        cutoff_at=utc(cutoff),
        input_sha256=sha,
        policy_version=snap["policy"],
        model_version=None,
        rule_hits=hits,
        graph_metrics=dict(
            cluster_size=None,
            shared_addr_accounts_7d=None,
            shared_device_accounts=None,
            truncated=False,
            snapshot_at=utc(cutoff),
        ),
        iforest_score=None,
        lgbm_fraud_prob=None,
        final_risk_score=score,
        decision=decision,
        is_shadow_mode=False,
        human_label=None,
        reason_codes=blocks,
        checks=checks,
        fact_ids=[f["id"] for f in snap["facts"]],
    )
    validate("ProductionEvaluation", result)
    snap["cutoff_at"] = utc(cutoff)
    item = c.execute(
        """insert into evaluation values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) on conflict do nothing returning eval_id""",
        (
            r["tenant_id"],
            result["eval_id"],
            rid,
            r["version"],
            snap["stage"],
            sha,
            snap["policy"],
            score,
            decision,
            Jsonb(snap),
            Jsonb(result),
            cutoff,
        ),
    ).fetchone()
    if not item:
        item = c.execute(
            "select eval_id from evaluation where return_id=%s and case_version=%s and input_sha256=%s",
            (rid, r["version"], sha),
        ).fetchone()
    if r["kind"] == "REFUND_ONLY" and r["deadline_at"] is None and r["version"] == 1:
        return r
    fresh = c.execute(
        "update return_case set latest_eval_id=%s where return_id=%s and version=%s returning *",
        (item["eval_id"], rid, r["version"]),
    ).fetchone()
    require(fresh, 409, "STALE_EVALUATION")
    if fresh["latest_eval_id"] != r["latest_eval_id"]:
        c.execute(
            """insert into outbox(tenant_id,event_id,event_type,resource_id,version,scope,request_id) values(%s,%s,'EVALUATED',%s,%s,%s,%s)""",
            (
                r["tenant_id"],
                uuid4(),
                rid,
                r["version"],
                Jsonb(dict(shop_id=r["shop_id"], eval_id=str(item["eval_id"]))),
                uuid4(),
            ),
        )
    return fresh

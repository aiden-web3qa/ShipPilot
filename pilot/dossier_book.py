"""Build one order context, preserving the distinct identities of individual claims."""

import json
import re

from core.common import digest, require
from pilot import dossier_store as store
from pilot import trade_read, trade_schema
from pilot.trade_api import iso
from pilot.trade_write import valid

SHIP = "ST-03"
RETURN = "RC-02"
JOBS = {"prepare", "seal", "release"}
STAFF = {"service", "risk", "manage"}
CONDITIONS = {
    "INTACT": "完好",
    "DAMAGED": "压伤",
    "WRONG": "疑似换品",
    "SHORT": "缺件",
    "UNCERTAIN": "待核实",
}


def get_order(c, source, oid):
    valid(source in ("SIM", "DESK") and isinstance(oid, str) and 1 <= len(oid) <= 128 and oid.isprintable())
    if source == "SIM":
        valid(re.fullmatch("[1-9][0-9]{0,7}", oid))
        require(trade_schema.exists(c), 409, "ORDER_EMPTY")
        c.execute("set local search_path=ship_trade,pg_catalog")
        raw = trade_read.detail(c, int(oid), True, False)
        for name in ("buyer", "history", "region"):
            del raw[name]
    else:
        raw = trade_read.existing(c, {"source": source, "id": oid}, True)
        gate = c.execute("""select read_enabled,write_enabled,revision from ship_p1.service_gate
                     where tenant_id='DEMO' and shop_id='SHOP-A'""").fetchone()
        require(gate and gate[0], 409, "DOSSIER_HOLD")
        raw.update(gate_revision=gate[2], writable=gate[1])
        rows = c.execute(
            """select r.return_id,r.version,r.reason_code,r.round_no,
          e.result->>'decision' from ship_p1.return_case r left join ship_p1.evaluation e
          on e.tenant_id=r.tenant_id and e.return_id=r.return_id and e.eval_id=r.latest_eval_id
          and e.result->'is_shadow_mode'='false'::jsonb
          where r.tenant_id='DEMO' and r.shop_id='SHOP-A' and r.order_id=%s""",
            (oid,),
        ).fetchall()
        enrich = {
            k: dict(revision=v, reason=code, round_no=risk_round, decision=d)
            for k, v, code, risk_round, d in rows
        }
        for case in raw["cases"]:
            case.update(enrich[case["id"]])
            sources = c.execute(
                """select e.evidence_id::text,e.mapping_version,e.version,e.manifest_sha256,
                e.integrity,e.completeness,e.station_id,e.manifest->>'purpose',e.manifest->'weight'->>'net_weight_g',
                exists(select 1 from ship_p1.hold h where h.tenant_id=e.tenant_id and h.evidence_id=e.evidence_id
                 and h.released_at is null) or exists(select 1 from ship_p1.binding_task t where t.tenant_id=e.tenant_id
                 and t.evidence_id=e.evidence_id and t.status='PENDING')
                from ship_p1.binding b join ship_p1.evidence e using(tenant_id,evidence_id,mapping_version)
                where b.tenant_id='DEMO' and b.order_id=%s and b.ended_at is null and
                 (b.return_id=%s or (b.return_id is null and e.manifest->>'purpose'='SHIPMENT'))
                 and b.package_id in (select p.package_id from ship_p1.parcel_line p
                 join ship_p1.return_line l using(tenant_id,package_line_id,order_id)
                 where p.tenant_id='DEMO' and p.order_id=%s and l.return_id=%s)
                 order by e.evidence_id""",
                (oid, case["id"], oid, case["id"]),
            ).fetchall()
            case["existing"] = [
                dict(
                    id=s[0],
                    mapping=s[1],
                    version=s[2],
                    manifest=s[3],
                    integrity=s[4],
                    completeness=s[5],
                    station=s[6],
                    purpose=s[7],
                    net=s[8],
                    held=s[9],
                )
                for s in sources
            ]
    return json.loads(json.dumps(raw, default=iso))


def relevant(events, cid):
    return [e for e in events if e["cid"] == cid or e["cid"] == ""]


def leg(events, cid):
    return next((e for e in reversed(events) if e["cid"] == cid and e["action"] in JOBS), None)


def fact(order, case):
    return {**{k: v for k, v in order.items() if k not in ("cases", "remaining", "revision")}, "case": case}


def inspect_case(order, case, events):
    cid = str(case["id"])
    physical = case["kind"] in ("RETURN", "RETURN_REFUND")
    src = relevant(events, cid)
    missing = []
    warnings = []
    required = ["", cid] if physical else [""]
    for ref in required:
        label = "退货" if ref else "发货"
        row = leg(src, ref)
        if not row or row["action"] != "seal":
            missing.append(label + "原片")
            continue
        body = row["body"]
        value = (case if ref else order).get("net")
        if value is not None and value != body["net_g"]:
            warnings.append(f"{label}账面 {value} 克，模拟采集 {body['net_g']} 克")
        if ref and case.get("condition") and case["condition"] != CONDITIONS.get(body["condition"]):
            warnings.append("退货登记与验货结果不同，请核对原片")
        if body.get("basis") != basis(order, ref):
            missing.append(label + "关联需重新核对")
    if physical and case["state"] == "OPEN" and case["kind"] == "RETURN":
        missing.append("实物收件")
    if any(x["held"] for x in case.get("existing", [])):
        missing.append("工位原件冻结或改绑中")
    if case["state"] == "CANCELLED":
        missing.append("售后已取消")
    if not any(e["action"] == "submit" for e in src):
        missing.append("售后说明")
    if case.get("scenario") == "SHADOW" and not any(
        e["action"] == "submit" and e["body"]["files"] for e in src
    ):
        missing.append("补拍照片")
    last = next((e for e in reversed(src) if e["action"] != "export"), None)
    stage = "INCOMPLETE" if missing else "READY"
    current = digest(fact(order, case))
    if last and last["action"] in ("judge", "request", "approve", "reject", "withdraw"):
        body = last["body"]
        if body["facts"] != current:
            warnings.append("订单或售后记录已变化，请重新复核")
        elif last["action"] in ("reject", "withdraw"):
            stage = "REWORK"
        elif last["action"] == "judge" and body["decision"] == "MORE":
            stage = "MORE"
        elif not missing:
            stage = {"judge": "JUDGED", "request": "REQUESTED", "approve": "APPROVED"}[last["action"]]
    return dict(
        cid=cid,
        physical=physical,
        missing=missing,
        warnings=warnings,
        stage=stage,
        facts=current,
        last=last,
    )


def basis(order, cid):
    # Stable identity fields only. Signing, receipt and case review are later business transitions.
    return digest(
        [
            order["id"],
            order["ordered"],
            order["lines"],
            order.get("shop"),
            next(
                ([x["id"], x["kind"], x.get("opened")] for x in order["cases"] if str(x["id"]) == cid), None
            ),
        ]
    )


def context(c, scope):
    order = get_order(c, *scope)
    events = store.history(c, *scope)
    return order, events


def present(order, events, rights, scope):
    office = bool(STAFF & rights)
    full = "manage" in rights
    cases = []
    for case in order["cases"]:
        info = inspect_case(order, case, events)
        info.pop("facts")
        last = info.pop("last")
        if office:
            if "existing" in case:
                info.update(
                    existing=[
                        {
                            k: v[k]
                            for k in ("station", "purpose", "integrity", "completeness", "net", "held")
                        }
                        for v in case["existing"]
                    ],
                    decision=case.get("decision"),
                    round_no=case.get("round_no"),
                )
            cases.append(dict(info, requested_by=last["actor"] if info["stage"] == "REQUESTED" else ""))
        else:
            cases.append(dict(cid=info["cid"], physical=info["physical"]))
    rows = []
    for e in events:
        kind = e["action"]
        row = {k: e[k] for k in ("cid", "version", "action", "at")}
        b = e["body"]
        if kind in JOBS:
            own = ("shipping" if not e["cid"] else "returns") in rights
            if not (office or own):
                continue
            row.update(
                {
                    k: b[k]
                    for k in (
                        "station",
                        "parcel",
                        "attempt",
                        "receipt",
                        "condition",
                        "net_g",
                        "gross_g",
                        "weights",
                        "note",
                        "digest",
                        "received_at",
                        "mode",
                        "approved_by",
                    )
                    if k in b
                }
            )
            if kind == "seal" and (full or own or office and "originals" in rights):
                row["files"] = b["files"]
        elif office:
            row.update(
                {k: b[k] for k in ("decision", "note", "warnings", "name", "sha256", "pin") if k in b}
            )
            if kind == "submit":
                row["files"] = b["files"]
        else:
            continue
        if office:
            row["actor"] = e["actor"]
        rows.append(row)
    return dict(
        source=scope[0],
        oid=scope[1],
        revision=order["revision"],
        version=len(events),
        events=rows,
        cases=cases,
        simulated=True,
        production_open=False,
    )

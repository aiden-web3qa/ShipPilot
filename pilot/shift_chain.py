"""Appendix D. One disposable database and two real capture pipelines, synthetic inputs only."""

import argparse
import json
import time
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx

from core import audit
from core.common import digest, now, utc
from core.evidence.register import coverage
from core.rules.weight import compare
from edge import intake
from edge.runtime import transaction
from edge.scale.service import TRACE, replay
from edge.sync import sync
from lab.cluster import temporary
from lab.replay import read
from lab.replay import verify as verify_fixture
from lab.runtime import laboratory
from lab.server import serve
from worker import bundle
from worker.anchor import anchor_once


def key():
    return str(uuid4())


def ensure(ok, code):
    if not ok:
        raise ValueError(code)


def checked(response, code=200):
    if response.status_code != code:
        raise ValueError((response.request.url.path, response.status_code, response.text[:240]))
    return response.json()


class Line:
    def __init__(self, env, client):
        self.env = env
        self.client = client
        self.steps = []
        self.trace = {"config_sha256": env.config_hash, "boot_id": env.boot}
        self.fixture = read("02")["exchanges"]

    def step(self, role, title, summary, **metrics):
        self.steps.append(
            dict(
                id=f"S{len(self.steps) + 1:02d}",
                role=role,
                title=title,
                passed=True,
                summary=summary,
                metrics=metrics,
            )
        )

    def post(self, path, body, actor, code=200, idem=None):
        station = {"picker": "ST-03", "receiver": "RC-02"}.get(actor)
        response = self.client.post(
            "/v1/" + path, json=body, headers=self.env.headers(actor, idem or key(), station)
        )
        return checked(response, code)

    def get(self, path, actor="lead"):
        return checked(self.client.get("/v1/" + path, headers=self.env.headers(actor)))

    def orders(self):
        verify_fixture(self.fixture)
        gaps = [coverage(self.fixture[i]["body"]["manifest"]) for i in (1, 8)]
        ensure(all("VIDEO_TOP" in v and "VIDEO_SIDE" in v for v in gaps), "FIXTURE_MEDIA")
        source = self.fixture[0]["body"]
        applied = self.post("orders/events", source, "adapter")
        repeated = self.post("orders/events", source, "adapter")
        ensure((applied["status"], repeated["status"]) == ("APPLIED", "DUPLICATE"), "SOURCE_REPLAY")
        with self.env.app.state.db.transaction("DEMO") as c:
            parcels = c.execute(
                "select package_id from parcel where order_id='O-2601' and active"
            ).fetchall()
        ensure([p["package_id"] for p in parcels] == ["P-01"], "PARCEL_COUNT")
        self.trace.update(order_id=source["order_id"], package_id=parcels[0]["package_id"])
        self.step(
            "订单对接人",
            "导入与重放",
            "样例签名有效，缺双路影像。另建模拟订单，重复投递后仍只有一个有效包裹。",
            source_version=applied["source_version"],
            replay=repeated["status"],
            active_parcels=len(parcels),
            fixture_gaps=gaps,
            source_sha256=digest(source),
        )

    def capture(self, outbound):
        env, h = self.env, self.client
        station, actor = ("ST-03", "picker") if outbound else ("RC-02", "receiver")
        ticket = self.post("shifts", env.shift_body(station), actor, 201)["body"]["shift_ticket_id"]
        state = checked(h.get("/edge/v1/station", headers=env.headers(actor, None, station)))
        label = "BOX-OUT" if outbound else "BOX-RET"
        commands = "/edge/v1/sessions/"

        def send(path, data, code):
            cmd = key()
            return checked(
                h.post(
                    path,
                    json=dict(data, command_id=cmd, shift_ticket_id=ticket),
                    headers={**env.local_headers(station), "Idempotency-Key": cmd},
                ),
                code,
            )

        def device(action, sid="", **params):
            return checked(
                h.post(
                    "/lab/device",
                    params=dict(station=station, action=action, sid=sid),
                    json=params,
                    headers={"X-Lab-Key": env.session},
                )
            )

        if outbound:
            device("offline")
        scan = send(
            "/edge/v1/scans",
            dict(
                station_version=state["station_version"],
                scan_value="OUT-0081" if outbound else "IN-9016",
                source="GUN",
                purpose="SHIPMENT" if outbound else "RETURN",
                unreadable_reason=None,
                local_ticket_id=label,
            ),
            202,
        )
        sid = scan["session_id"]

        def status():
            return checked(h.get(commands + sid, headers=env.local_headers(station)))

        def wait_for(target):
            end = time.monotonic() + 12
            while time.monotonic() < end:
                current = status()["state"]
                if current == target:
                    return
                time.sleep(0.05)
            raise ValueError((target, current))

        def command(action, **values):
            return send(
                commands + sid + "/commands",
                dict(
                    session_version=status()["session_version"],
                    controller_epoch=state["controller_epoch"],
                    action=action,
                    **values,
                ),
                202,
            )

        wait_for("RECORDING")
        tare = dict(packaging_g=180 if outbound else 160, ice_g=300 if outbound else 0, other_tare_g=0)
        if outbound:
            env.supervisor.replay(sid, "standard", measurements=tare)
        else:
            device("outside", sid, slot="DEMO-B", hand_off_id="DEMO-H")
            time.sleep(0.35)
            # Same simulated jitter, translated to a returned gross of 1910 g.
            with transaction(env.edge) as c:
                replay(c, sid, "standard", measurements=tare, gross_trace=[v - 370 for v in TRACE])
            device("unpack", sid)
        command("SET_TARE", **tare, tare_record_id=key())
        if not outbound:
            device("components", sid, goods_g=1750)
        time.sleep(0.35)
        command("SEAL", weight_version=2, seal_ref="F-28")
        wait_for("SEALED")
        with transaction(env.edge) as c:
            row = c.execute(
                """select s.body,t.state,s.binding_json from sealed_manifest s
               join transfer t using(tenant,evidence_id) join local_session l using(tenant,evidence_id)
               where l.session_id=?""",
                (sid,),
            ).fetchone()
            manifest = json.loads(row["body"])
            if outbound:
                ensure(
                    station in env.supervisor.offline and not json.loads(row["binding_json"])["order_id"],
                    "OFFLINE_BINDING",
                )
        ensure(row["state"] == "HASHED" and not coverage(manifest), ("CAPTURE", coverage(manifest)))
        weight = manifest["weight"]
        ensure(
            (weight["gross_weight_g"], weight["net_weight_g"])
            == ((2280, 1800) if outbound else (1910, 1750)),
            "WEIGHT",
        )
        if outbound:
            self.step(
                "打包员",
                "离线录制与封存",
                "发货台离线封存，毛重 2,280 克，扣除箱重 180 克和冰袋 300 克，净重 1,800 克。材料留在本机待传。",
                station=station,
                pending=row["state"],
                gross_g=weight["gross_weight_g"],
                net_g=weight["net_weight_g"],
                assets=len(manifest["assets"]),
                session_id=sid,
            )
            device("online")
        return manifest

    def sync(self, m, drop=False):
        env, eid = self.env, m["evidence_id"]
        base = len(env.storage.events)

        def upload():
            return sync(
                env.edge,
                env.boot,
                eid,
                self.client,
                lambda cmd=None: env.headers(m["operator_id"], cmd, m["station_id"]),
                env.keys,
                env.worker.once,
                {"drop_complete": drop},
            )

        result = upload()
        ensure(result["integrity"] == "VERIFIED" and result["completeness"] == "COMPLETE", "RECEIPT")
        ensure(upload()["receipt"] == result["receipt"], "RECEIPT_REPLAY")
        objs = result["receipt"]["body"]["objects"]
        merged = [(e["upload"], e["version"]) for e in env.storage.events[base:] if e["op"] == "MERGE"]
        ensure(
            sorted(merged) == sorted((o["object_ref"], o["version_id"]) for o in objs)
            and len(merged) == len(m["assets"])
            and len({v[0] for v in merged}) == len(merged),
            "MERGE",
        )
        self.trace[m["purpose"].lower()] = dict(
            evidence_id=eid,
            manifest_sha256=digest(m),
            receipt_id=result["receipt"]["body"]["receipt_id"],
            time_proof=result["time_proof"],
            integrity=result["integrity"],
            completeness=result["completeness"],
            assets=len(objs),
        )
        if drop:
            with transaction(env.edge) as c:
                count = c.execute(
                    """select count(*) from retry_log where evidence_id=?
                                  and detail='READ_AFTER_MERGE'""",
                    (eid,),
                ).fetchone()[0]
            ensure(count == 1 and result["binding"] == "UNBOUND", "LOST_MERGE_RESPONSE")
            resolved = self.bind(result, "O-2601", "P-01")
            self.step(
                "运维人员",
                "复网补传与认领",
                f"一次合并回包丢失，查询原会话后恢复。{len(merged)} 件材料均只合并一次，双人确认了离线包裹归属。",
                read_after_merge=count,
                objects=len(merged),
                mapping_version=resolved["mapping_version"],
                receipt_verified=True,
            )
        return result

    def bind(self, result, order, package):
        mv = result["mapping_version"]
        body = dict(
            evidence_version=result["version"],
            from_mapping_version=mv or None,
            to_order_id=order,
            to_package_id=package,
            to_return_id=None,
            reason="模拟核对包裹归属",
        )
        request = self.post("evidence/" + result["evidence_id"] + "/binding-requests", body, "lead", 201)
        resolved = self.post(
            "binding-requests/" + request["binding_request_id"] + "/resolution",
            dict(
                request_version=1,
                expected_evidence_version=result["version"],
                action="ACCEPT",
                reason="已独立核对模拟包裹",
            ),
            "both",
        )
        ensure(resolved["status"] == "RESOLVED" and resolved["mapping_version"] == mv + 1, "BINDING")
        return resolved

    def receive(self):
        case = dict(
            self.fixture[7]["body"], deadline_at=utc(now() + timedelta(days=1)), occurred_at=utc(now())
        )
        self.post("returns", case, "adapter", 201)
        m = self.capture(False)
        evidence = self.sync(m)
        ensure(evidence["return_id"] == "R-01", "CASE_MISMATCH")
        ticket = m["local_ticket_id"]
        eid = m["evidence_id"]
        inspection = dict(
            self.fixture[15]["body"],
            weight_version=m["weight"]["weight_version"],
            evidence_id=eid,
            asset_ids=[a["asset_id"] for a in m["assets"]],
            condition_notes=["模拟开箱，冰袋为零，独立复称一致。"],
        )
        intake.enqueue(
            self.env.edge,
            ticket,
            "R-01",
            dict(case_version=1, evidence_id=eid, mapping_version=evidence["mapping_version"]),
            inspection,
        )

        def submit(path, data, idem):
            return self.post(path, data, "receiver", 202 if path.endswith("inspections") else 201, idem)

        recorded = intake.flush(self.env.edge, ticket, submit)
        ensure(recorded["case_version"] == 3 and not recorded["alert_flags"], ("INSPECTION", recorded))
        ensure(intake.flush(self.env.edge, ticket, submit) == recorded, "INTAKE_REPLAY")
        self.trace.update(return_id=case["return_id"], inspect_id=recorded["inspect_id"])
        self.step(
            "收货员",
            "退件交接与开箱",
            "退件号与申请相符。毛重 1,910 克，包材 160 克，无冰袋，净重 1,750 克。交接与拆箱记录已复核。",
            station=m["station_id"],
            session_id=m["session_id"],
            gross_g=m["weight"]["gross_weight_g"],
            net_g=m["weight"]["net_weight_g"],
            case_version=recorded["case_version"],
            replayed=True,
        )
        return m

    def review(self, shipped, returned):
        state = self.get("returns/R-01", "reviewer")
        evaluation = state["latest_eval"]
        rule = read("03")["weight_rule"]
        inputs = dict(
            outbound=shipped["weight"]["net_weight_g"],
            returned=returned["weight"]["net_weight_g"],
            hours=72,
            category="BERRY",
            band="DEMO_COOL",
            ice=shipped["weight"]["has_ice_pack"],
            scope="FULL",
            clock=True,
            complete=True,
        )
        snapshots = []
        for rev, approved in enumerate((False, True, True), 1):
            sample = dict(inputs, input_version=rev, packaging_g=returned["weight"]["packaging_g"])
            if rev == 3:
                sample.update(returned=None, packaging_g=None)
            sandbox = dict(rule, approved=approved)
            result = compare(**{k: sample[k] for k in inputs}, rules=[sandbox])
            snapshots.append(
                dict(input=sample, rule_sha256=digest(sandbox), approved=approved, result=result)
            )
        results = [s["result"] for s in snapshots]
        ensure(
            [r["outcome"] for r in results] == ["UNAPPROVED", "CHECKED", "MISSING"]
            and results[1]["threshold"] == 82
            and results[1]["delta"] == 50
            and results[1]["points"] == 0
            and results[2]["delta"] is None,
            "SANDBOX_RULE",
        )
        ids = [shipped["evidence_id"], returned["evidence_id"]]
        stage = self.get("returns/R-01", "reviewer")
        materials = self.get("returns/R-01/materials", "reviewer")
        ensure(len(materials["items"]) == 2 and stage["status"] == "IN_REVIEW", "REVIEW")
        with self.env.app.state.db.transaction("DEMO") as c:
            old = c.execute(
                "select result from evaluation where eval_id=%s", (evaluation["eval_id"],)
            ).fetchone()["result"]
        ensure(
            old == evaluation
            and all(
                self.get("evidence/" + m["evidence_id"])["manifest_sha256"] == digest(m)
                for m in [shipped, returned]
            ),
            "IMMUTABILITY",
        )
        self.trace.update(eval_id=evaluation["eval_id"], evaluation_sha256=digest(evaluation))
        self.step(
            "审核员",
            "净重与三次演算",
            "净重差 50 克。未核准规则不判断。按模拟温区和 72 小时演算，差额在 82 克阈值内。包材未知时无法计算。原案保留人工复核。",
            delta_g=int(results[1]["delta"]),
            threshold_g=int(results[1]["threshold"]),
            sandbox=snapshots,
            original_evaluation_unchanged=True,
            review=stage["status"],
        )
        return dict(self.fixture[19]["body"], case_version=stage["version"], evidence_ids=ids)

    def export(self, req):
        enqueued = self.post("exports", req, "appeal", 202)
        ensure(self.env.exports.once(), "EXPORT_QUEUE")
        return self.get("exports/" + enqueued["export_id"], "appeal")

    def appeal(self, req):
        job = self.export(req)
        ensure(job["status"] == "READY", ("INTERNAL_PACKAGE", job))
        path = "exports/" + job["export_id"]
        headers = self.env.headers("appeal")
        preview = self.client.get("/v1/" + path + "/preview", headers=headers)
        ensure(preview.status_code == 200 and preview.content.startswith(b"%PDF"), "PREVIEW")
        grant = self.post(
            path + "/grants",
            dict(
                export_version=job["version"],
                purpose="INTERNAL",
                recipient_ref="shift-team",
                reason="模拟复核封签",
            ),
            "appeal",
            201,
        )
        url = "/v1/downloads/" + grant["grant_id"]
        packet = self.client.get(url, headers=headers)
        ensure(packet.status_code == 200 and bundle.sha(packet.content) == job["zip_sha256"], "DOWNLOAD")
        verified = bundle.verify(packet.content, self.env.exports.key.public_key())
        ensure(verified["snapshot_id"] == job["snapshot_id"], "SNAPSHOT")
        target: dict = dict(
            self.fixture[0]["body"],
            order_id="O-CORRECTED",
            external_order_no="EXT-CORRECTED",
            event_id=key(),
        )
        target["packages"][0].update(package_id="P-CORRECTED", tracking_no="OUT-CORRECTED")
        target["packages"][0]["lines"][0]["package_line_id"] = "L-CORRECTED"
        ensure(self.post("orders/events", target, "adapter")["status"] == "APPLIED", "TARGET_ORDER")
        shipped, returned = req["evidence_ids"]
        binding = self.bind(self.get("evidence/" + shipped), target["order_id"], "P-CORRECTED")
        denied = self.client.get(url, headers=headers).status_code
        ensure(
            denied == 404
            and self.get(path, "appeal")["status"] == "REVOKED"
            and job["export_id"] in binding["affected_exports"],
            "STALE_GRANT",
        )
        current = self.get("returns/R-01", "reviewer")
        missing = dict(req, case_version=current["version"], evidence_ids=[returned])
        new = self.export(missing)
        blocked = self.export(dict(missing, purpose="SUBMISSION", platform="PDD", approval_id=key()))
        ensure(
            new["status"] == "PREVIEW_ONLY"
            and "MISSING_MEDIA" in new["blocking_reasons"]
            and new["snapshot_id"] != job["snapshot_id"]
            and blocked["status"] == "BLOCKED"
            and "MISSING_MEDIA" in blocked["blocking_reasons"]
            and not blocked["zip_sha256"],
            "REBUILD",
        )
        corrected = self.get("evidence/" + shipped)
        ensure(
            corrected["package_id"] == "P-CORRECTED"
            and corrected["mapping_version"] == 2
            and corrected["manifest_sha256"] == self.trace["shipment"]["manifest_sha256"],
            "BINDING_CHECK",
        )
        self.trace.update(
            export_id=job["export_id"],
            zip_sha256=job["zip_sha256"],
            snapshot_id=job["snapshot_id"],
            revised_snapshot_id=new["snapshot_id"],
        )
        self.step(
            "申诉专员",
            "内部验包与改绑",
            "已核验 PDF 预览和内部材料包。模拟改绑后旧授权返回 404，原案重建快照仅可预览，缺发货影像时禁止外发。",
            verified_files=len(verified["files"]),
            mapping_version=corrected["mapping_version"],
            revoked_status=denied,
            revised_status=new["status"],
            submission=blocked["status"],
            blockers=blocked["blocking_reasons"],
        )

    def inspect(self):
        env = self.env
        anchor = anchor_once(env.dsns["anchor"], "DEMO", env.vault, env.anchor_sign)
        rows = audit.audit_rows(env.dsns["inspector"], "DEMO")
        checked_chain = audit.validate_chain(rows, anchor, env.anchor_sign.public_key(), "DEMO")
        ensure(
            checked_chain["anchored"] == len(rows) > 0 and checked_chain["unchecked_tail"] == 0,
            "UNANCHORED",
        )
        actions = [r["action"] for r in rows if r["resource_id"] == self.trace["export_id"]]
        ensure("READ_BEGIN" in actions and any("EXPORT" in k for k in actions), ("AUDIT_ACTIONS", actions))
        source = [
            str(r["request_id"])
            for r in rows
            if r["resource_id"] == "O-2601" and r["action"] in {"ORDER_APPLIED", "ORDER_DUPLICATE"}
        ]
        ensure(len(set(source)) == 2, "SOURCE_REQUESTS")
        self.trace.update(source_requests=source, audit_head=checked_chain["head"])
        self.step(
            "审计员",
            "核查访问与锚点",
            f"{len(rows)} 条审计记录已与独立文件中的签名锚点比对，未核验尾部为零。两份清单均完整，使用本机服务端签时。",
            export_actions=actions,
            **checked_chain,
        )

    def execute(self):
        self.orders()
        shipped = self.capture(True)
        self.sync(shipped, True)
        returned = self.receive()
        request = self.review(shipped, returned)
        self.appeal(request)
        self.inspect()
        doc = dict(
            version="shift-v1",
            simulated=True,
            production_open=False,
            field_signed=False,
            passed=True,
            run_id=key(),
            at=utc(now()),
            summary="七个岗位已完成同一笔模拟发货与退件联调，旧授权失效，正式外发保持关闭。",
            steps=self.steps,
            trace=self.trace,
            limitations=[
                "本机双工位合成影像与称重，离线只模拟工位断连。未验证真实相机、秤或公网。",
                "温区、72 小时暴露时长和阈值只用于独立演算，未修改生效策略。",
                "改绑是故障注入。锚点在同机独立目录，未接入外部授时或正式平台。",
            ],
        )
        result = dict(doc, sha256=digest(doc))
        verify(result)
        return result


def run():
    with (
        TemporaryDirectory(prefix="ship-shift-") as wd,
        temporary() as owner,
        laboratory(owner, Path(wd), pilot=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=30) as client,
    ):
        return Line(env, client).execute()


def verify(report):
    """Check scope, report checksum and cross-step invariants. Trust requires a separate pin."""
    try:
        ensure(digest({k: v for k, v in report.items() if k != "sha256"}) == report["sha256"], "CHECKSUM")
        ensure(
            report["version"] == "shift-v1"
            and report["simulated"] is True
            and report["passed"] is True
            and report["production_open"] is False
            and report["field_signed"] is False,
            "SCOPE",
        )
        steps = report["steps"]
        ensure(
            len(steps) == 7
            and all(s["id"] == f"S{n:02d}" and s["passed"] is True for n, s in enumerate(steps, 1)),
            "STEPS",
        )
        order, ship, ops, ret, review, appeal, inspector = [s["metrics"] for s in steps]
        trace = report["trace"]
        ensure(
            order["active_parcels"] == 1
            and order["replay"] == "DUPLICATE"
            and ship["net_g"] - ret["net_g"] == review["delta_g"] == 50
            and review["threshold_g"] == 82
            and ops["read_after_merge"] == 1
            and ops["receipt_verified"] is True
            and ops["objects"] == ship["assets"] == trace["shipment"]["assets"],
            "MATERIAL",
        )
        ensure(
            appeal["revoked_status"] == 404
            and appeal["submission"] == "BLOCKED"
            and appeal["revised_status"] == "PREVIEW_ONLY"
            and "MISSING_MEDIA" in appeal["blockers"]
            and trace["snapshot_id"] != trace["revised_snapshot_id"],
            "REASSIGN",
        )
        ensure(
            inspector["unchecked_tail"] == 0
            and inspector["anchored"] > 0
            and trace["audit_head"] == inspector["head"]
            and "READ_BEGIN" in inspector["export_actions"],
            "AUDIT",
        )
        return report["sha256"]
    except (KeyError, TypeError, AttributeError) as e:
        raise ValueError("INVALID_REPORT") from e


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--output", type=Path)
    group.add_argument("--verify", type=Path)
    args = parser.parse_args()
    if args.verify:
        print("PASS", verify(json.loads(args.verify.read_bytes())))
        return
    target = args.output or Path("artifacts/shift/chain.json")
    report = run()
    target.parent.mkdir(exist_ok=True, parents=True)
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", "utf8")
    print("PASS", len(report["steps"]), verify(json.loads(target.read_bytes())))


if __name__ == "__main__":
    main()

"""Additional release-matrix checks with temporary databases only."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import psycopg

from core import audit, cases, grants
from core.common import digest, now, utc
from lab.replay import read
from tests.e2e.test_handoff30 import setup30 as setup30
from tests.test_delivery30 import export, pull
from tests.test_evidence_api import history as history
from tests.test_evidence_api import submit as historic
from tests.test_service import key, order, push
from tests.test_workflow24 import case, get, post
from tests.test_workflow24 import warehouse as warehouse
from tests.traces30 import save


def test_parallel_exports_and_delivery_rebind(warehouse, setup30):
    env, h = warehouse
    _, req, _ = setup30
    barrier = Barrier(2, timeout=15)

    def submit_one(i):
        barrier.wait()
        return post(warehouse, "exports", req, "lead", 202)

    with ThreadPoolExecutor(max_workers=2) as pool:
        operations = list(pool.map(submit_one, range(2)))
    assert len({x["export_id"] for x in operations}) == 2
    post(warehouse, "exports", dict(req, case_version=2), "lead", 409)
    assert env.exports.once() and env.exports.once()
    assert all(get(warehouse, "exports/" + j["export_id"], "lead")["status"] == "READY" for j in operations)
    records = audit.audit_rows(env.dsns["inspector"], "DEMO")
    result = audit.validate_chain(records, None, None, "DEMO")
    done = [row["chain_seq"] for row in records if row["action"] == "requestExport"]
    assert len(done) == 2 and done[0] < done[1]
    with env.app.state.db.transaction("DEMO") as c:
        assert c.execute("select count(*) n from export_job").fetchone()["n"] == 2
        seal = grants.stamp(c, cases.case(c, "R-01"))[2]
    save("parallel-export.json", dict(**result, concurrent=2, committed=done, stale_http=409))
    req = dict(req, purpose="SUBMISSION", platform="PDD", approval_id=key())
    with psycopg.connect(env.owner) as c:
        c.execute(
            "update ship_p1.service_gate set submission_enabled=true where tenant_id='DEMO' and shop_id='SHOP-A'"
        )
        c.execute(
            "insert into ship_p1.export_approval values('DEMO',%s,'SHOP-A',%s,'mock-platform','both',now()+interval '1 hour',null)",
            (req["approval_id"], digest([req, seal])),
        )
    j = export(warehouse, req)
    assert j["status"] == "READY"
    path = "exports/" + j["export_id"]
    args = dict(
        export_version=j["version"], purpose="SUBMISSION", recipient_ref="mock-platform", reason="演练"
    )
    g = post(warehouse, path + "/grants", args, "lead", 201)
    assert pull(warehouse, g, span="bytes=0-20").status_code == 206
    assert pull(warehouse, g).is_success
    proof = dict(
        export_version=j["version"],
        reference="SIM-REBIND",
        submitted_at=utc(now()),
        recipient_ref="mock-platform",
        files=[dict(name="archive.zip", sha256=j["zip_sha256"])],
    )
    d = post(warehouse, path + "/deliveries", proof, "lead", 201)
    eid = req["evidence_ids"][0]
    before = get(warehouse, "evidence/" + eid)
    target = order("matrix30")
    assert push(h, env, target).is_success
    link = dict(
        evidence_version=2,
        from_mapping_version=1,
        to_order_id=target["order_id"],
        to_package_id=target["packages"][0]["package_id"],
        to_return_id=None,
        reason="核对原箱",
    )
    t = post(warehouse, "evidence/" + eid + "/binding-requests", link, "lead", 201)
    post(
        warehouse,
        "binding-requests/" + t["binding_request_id"] + "/resolution",
        dict(request_version=1, expected_evidence_version=2, action="ACCEPT", reason="核对"),
        "both",
    )
    assert pull(warehouse, g, span="bytes=21-").status_code == 404
    post(warehouse, path + "/grants", args, "lead", 409)
    assert get(warehouse, path, "lead")["status"] == "REVOKED"
    after = get(warehouse, "evidence/" + eid)
    assert before["receipt"] == after["receipt"]
    import json

    from edge.runtime import transaction
    from edge.verify import verify

    with transaction(env.edge) as c:
        manifest = json.loads(
            c.execute("select body from sealed_manifest where evidence_id=?", (eid,)).fetchone()[0]
        )
    packet = after["receipt"]
    assert verify(packet, manifest, "DEMO", packet["body"]["objects"], env.keys)
    with env.app.state.db.transaction("DEMO") as c:
        item = c.execute(
            "select owner_id,due_at,recipient_ref,correction_due from correction join delivery using(tenant_id,delivery_id) where delivery_id=%s",
            (d["delivery_id"],),
        ).fetchone()
        assert item["correction_due"] and item["recipient_ref"] == "mock-platform"
        assert c.execute("select count(*) n from export_job where status='REVOKED'").fetchone()["n"] == 3
    save(
        "rebind-delivery.json",
        dict(
            simulation=True,
            external_contact=False,
            purpose="SUBMISSION",
            range_before=206,
            range_after=404,
            new_grant_http=409,
            receipt_valid=True,
            revoked_exports=3,
            correction=item,
        ),
    )


def test_cancelled_inspection(history):
    line = history
    env, http = line
    from tests.test_returns import change

    b, r = case(line, "disposal")
    from copy import deepcopy

    from core.common import digest

    packet = deepcopy(read("02")["exchanges"][8]["body"])
    m = packet["manifest"]
    m.update(
        session_id=key(), evidence_id=key(), local_ticket_id="late-30", scan_value=b["expected_tracking"][0]
    )
    m["assets"][0]["asset_id"] = key()
    with psycopg.connect(env.owner) as c:
        pkg = c.execute(
            "select package_id from ship_p1.parcel where order_id=%s", (b["order_id"],)
        ).fetchone()[0]
    packet.update(
        order_id=b["order_id"], return_id=b["return_id"], package_id=pkg, manifest_sha256=digest(m)
    )
    assert historic(line, packet).is_success
    assert change(http, env, b, "CANCEL").is_success
    held = post(
        line,
        "custody",
        dict(
            local_ticket_id="late-30",
            station_id="RC-02",
            hand_off_id="late",
            slot="D-3",
            arrival_at=utc(now()),
            evidence_id=m["evidence_id"],
            parent_ticket=None,
        ),
        "receiver",
        201,
    )
    assert held["state"] == "REVIEW"
    with env.app.state.db.transaction("DEMO") as c:
        task = c.execute(
            "select a.owner_id,a.reason,c.slot,c.state from custody c join assignment a using(tenant_id,local_ticket_id) where a.task_id=%s",
            (held["work_id"],),
        ).fetchone()
        assert task["owner_id"] and task["slot"] == "D-3"

    state = get(line, "returns/" + b["return_id"])
    assert state["status"] == "CANCELLED"
    attempt = dict(
        read("02")["exchanges"][15]["body"],
        case_version=state["version"],
        evidence_id=m["evidence_id"],
        asset_ids=[m["assets"][0]["asset_id"]],
        intake_id=key(),
        observed_tracking=b["expected_tracking"][0],
    )
    denied = http.post(
        "/v1/returns/" + b["return_id"] + "/inspections",
        headers=env.headers("receiver", key(), "RC-02"),
        json=attempt,
    )
    assert denied.status_code == 409 and denied.json()["code"] == "NOT_INSPECTABLE", denied.text
    current = get(line, "returns/" + b["return_id"])
    assert (
        current["status"] == "CANCELLED"
        and current["version"] == state["version"]
        and not current["inspection_ids"]
    )
    save(
        "cancel-check.json",
        dict(
            state=current["status"],
            version=state["version"],
            task=task,
            inspection_http=409,
            reason=denied.json()["code"],
            inspections=0,
        ),
    )

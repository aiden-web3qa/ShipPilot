import json
from datetime import timedelta

import psycopg
import pytest

from core.common import now, utc
from edge.runtime import transaction
from lab.replay import read
from tests.test_evidence_api import history as history
from tests.test_evidence_api import submit as historic
from tests.test_pipeline import make_session
from tests.test_pipeline import submit as sign
from tests.test_returns import balance, create, submit
from tests.test_service import key
from tests.traces24 import save, trace


def post(line, path, body, who="reviewer", code=200, idem=None):
    env, h = line
    cert = {"receiver": "RC-02", "picker": "ST-03"}.get(who)
    r = h.post("/v1/" + path, json=body, headers=env.headers(who, idem or key(), cert))
    assert r.status_code == code, (path, r.status_code, r.text)
    return trace(who, path, body, r)


def get(line, path, who="reviewer", code=200):
    env, h = line
    r = h.get("/v1/" + path, headers=env.headers(who))
    assert r.status_code == code, (path, r.status_code, r.text)
    return trace(who, path, {}, r)


def case(line, tag, qty=1):
    env, h = line
    b = create(tag, h, env, qty)
    b["deadline_at"] = utc(now() + timedelta(days=2))
    r = submit(h, env, b)
    assert r.status_code == 201, r.text
    return b, r.json()


def test_D21_custody_split(env, http):
    line = env, http
    b = dict(
        local_ticket_id="BOX-G",
        station_id="RC-02",
        hand_off_id="batch",
        slot="A-1",
        arrival_at=utc(now()),
        evidence_id=None,
        parent_ticket=None,
    )
    r = post(line, "custody", b, "receiver", 201)
    assert r["state"] == "HELD" and r["work_id"]
    assert post(line, "custody", b, "receiver", 201) == r
    post(line, "custody", dict(b, slot="X"), "receiver", 409)
    for ticket in ("sub1", "sub2"):
        assert (
            post(line, "custody", dict(b, local_ticket_id=ticket, parent_ticket="BOX-G"), "receiver", 201)[
                "state"
            ]
            == "HELD"
        )
    with env.app.state.db.transaction("DEMO") as c:
        assert (
            c.execute("select state from custody where local_ticket_id='BOX-G'").fetchone()["state"]
            == "SPLIT"
        )


def test_D22_sample_15_to_19(history):
    xs = read("02")["exchanges"]
    for idx in (1, 8):
        assert historic(history, xs[idx]["body"]).is_success
    b = xs[14]["body"]
    path = "returns/R-01"
    r = post(history, path + "/receipts", b, "receiver", 201)
    assert r["case_version"] == 2
    assert post(history, path + "/receipts", b, "receiver", 201) == r
    check = dict(xs[15]["body"], intake_id=r["intake_id"])
    post(
        history,
        path + "/inspections",
        dict(check, asset_ids=[xs[1]["body"]["manifest"]["assets"][0]["asset_id"]]),
        "receiver",
        409,
    )
    post(history, path + "/inspections", dict(check, weight_version=4), "receiver", 409)
    post(history, path + "/inspections", dict(check, net_weight_g=1), "receiver", 422)
    out = post(history, path + "/inspections", check, "receiver", 202)
    assert get(history, "inspections/" + out["inspect_id"]) == out
    assert out["case_version"] == 3 and out["tracking_matched"] is None and out["yolo_defects"] is None
    get(history, "inspections/" + out["inspect_id"], "reviewerB", 404)
    state = get(history, path)
    evaluation = state["latest_eval"]
    assert evaluation["final_risk_score"] == 0 and evaluation["decision"] == "MANUAL_REVIEW"
    assert "MISSING_MEDIA" in out["alert_flags"]
    body = dict(xs[18]["body"], eval_id=evaluation["eval_id"])
    post(history, path + "/reviews", dict(body, action="APPROVE"), "reviewer", 409)
    with history[0].app.state.db.transaction("DEMO") as c:
        saved = c.execute(
            "select result,input_snapshot from evaluation where eval_id=%s", (evaluation["eval_id"],)
        ).fetchone()
        assert saved["result"] == evaluation
        save("evaluation", saved)
    updated = post(history, path + "/reviews", body)
    save("inspection", dict(intake=r, inspection=out, case=state, review=updated))
    assert updated["version"] == 4 and updated["status"] == "NEED_INFO"
    post(history, path + "/reviews", dict(body, action="APPROVE"), "both", 409)
    later = post(
        history,
        path + "/inspections",
        dict(check, case_version=4, input_version=2, scope="PARTIAL"),
        "receiver",
        202,
    )
    assert (
        later["case_version"] == 5
        and get(history, "inspections/" + out["inspect_id"])["status"] == "SUPERSEDED"
    )
    assert get(history, path)["latest_eval"]["checks"][0]["outcome"] == "NOT_APPLICABLE"


def test_D24_stale_review_and_work(env, http):
    line = env, http
    b, r = case(line, "pending24")
    assert r["latest_eval"]["stage"] == "APPLICATION"
    body = dict(
        action="REQUEST_INFO",
        eval_id=r["latest_eval"]["eval_id"],
        evidence_ids=[],
        reason="verify",
        case_version=1,
    )
    path = "returns/" + b["return_id"]
    post(line, path + "/reviews", dict(body, eval_id=key()), "reviewer", 409)
    result = post(line, path + "/reviews", body)
    assert result["status"] == "NEED_INFO"
    post(line, path + "/reviews", body, "both", 409)
    q = dict(state="OPEN", limit=100, cursor=None)
    rows = post(line, "work/search", q, "both")["items"]
    row = next(x for x in rows if x["return_id"] == r["return_id"])
    assert not any(
        x["return_id"] == r["return_id"] for x in post(line, "work/search", q, "reviewerB")["items"]
    )
    move = dict(
        action="REASSIGN",
        owner_id="reviewer",
        due_at=utc(now() + timedelta(hours=1)),
        version=1,
        reason="handoff",
    )
    op = "work/" + row["task_id"] + "/actions"
    post(line, op, dict(move, owner_id="reviewerB"), "both", 403)
    assert post(line, op, move, "both")["version"] == 2
    post(line, op, move, "both", 409)
    amend = dict(
        action="REPLACE_TRACKING",
        case_version=2,
        reason="changed",
        tracking_numbers=["NEW24"],
        evidence_ids=[],
    )
    new = post(line, path + "/amendments", amend, "both")
    assert new["version"] == 3 and new["latest_eval"]["eval_id"] != body["eval_id"]
    cancel = post(
        line,
        path + "/reviews",
        dict(body, action="CANCEL", case_version=3, eval_id=new["latest_eval"]["eval_id"]),
    )
    assert cancel["status"] == "CANCELLED" and balance(env, b) == (1, 0, 0)


def test_D24_allocations_and_reopen(env, http):
    line = env, http
    b = create("partial24", http, env, 2)
    b["lines"][0]["quantity"] = 2
    assert submit(http, env, b).is_success
    rid = b["return_id"]
    path = "returns/" + rid
    out = dict(
        case_version=1,
        source="PLATFORM",
        outcome_code="PARTIAL",
        reference="REF-24",
        occurred_at=utc(now()),
        round_no=1,
    )
    assert post(line, path + "/outcomes", out, "adapter")["status"] != "CLOSED"
    assert balance(env, b) == (2, 2, 0)
    f = dict(
        case_version=1,
        action="RECORD",
        code="ALLOCATION",
        reason="分摊",
        lines=[dict(b["lines"][0], quantity=1)],
        source_ref=out["reference"],
        evidence_ids=[],
        fact_id=None,
    )
    fid = post(line, path + "/facts", f, "reviewer", 201)["fact_id"]
    f.update(action="CONFIRM", fact_id=fid, case_version=2)
    post(line, path + "/facts", f, "reviewer", 403)
    assert post(line, path + "/facts", f, "both", 201)["valid"]
    out["case_version"] = 3
    assert post(line, path + "/outcomes", out, "adapter")["status"] == "CLOSED"
    assert post(line, path + "/outcomes", out, "adapter")["version"] == 4
    assert balance(env, b) == (2, 0, 1)
    op = dict(case_version=4, action="REOPEN", reason="复核", evidence_ids=[], tracking_numbers=[])
    post(line, path + "/amendments", op, "reviewer", 403)
    assert post(line, path + "/amendments", op, "both")["round_no"] == 2
    stale = post(line, path + "/outcomes", dict(out, reference="OLD", case_version=5), "adapter")
    assert stale["version"] == 5 and stale["status"] == "IN_REVIEW" and balance(env, b) == (2, 0, 1)
    with env.app.state.db.transaction("DEMO") as c:
        save(
            "outcomes",
            dict(
                case=stale,
                inbox=c.execute(
                    "select reference,state from outcome_inbox where return_id=%s order by reference",
                    (rid,),
                ).fetchall(),
                balance=balance(env, b),
            ),
        )
        assert (
            c.execute("select state from outcome_inbox where reference='OLD'").fetchone()["state"]
            == "REVIEW"
        )


@pytest.fixture(scope="module")
def warehouse(tmp_path_factory):
    import httpx

    from lab.cluster import temporary
    from lab.runtime import laboratory
    from lab.server import serve

    with (
        temporary() as pg,
        laboratory(pg, tmp_path_factory.mktemp("warehouse")) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=25) as h,
    ):
        post((env, h), "orders/events", read("02")["exchanges"][0]["body"], "adapter")
        yield env, h


def shipment(warehouse):
    env, h = warehouse
    eid = make_session(env, h, label="SHIP-" + key()[:5])
    data = sign(env, h, eid)
    assets = data["receipt"]["body"]["objects"]
    req = dict(
        receipt_id=data["receipt"]["body"]["receipt_id"],
        manifest_sha256=data["manifest_sha256"],
        expected_evidence_version=data["version"],
        expected_mapping_version=data["mapping_version"],
        asset_ids=[a["asset_id"] for a in assets],
        cleanup_batch=key(),
    )
    return eid, req, assets


def allow(env, eid):
    with psycopg.connect(env.owner) as c:
        c.execute(
            "update ship_p1.evidence set retain_until=clock_timestamp()-interval '1 hour' where evidence_id=%s",
            (eid,),
        )


def test_D19_hold_offline_restore(warehouse):
    env, h = warehouse
    eid, req, assets = shipment(warehouse)
    url = "evidence/" + eid
    post(warehouse, url + "/release-permits", req, "picker", 409)
    allow(env, eid)
    permit = post(warehouse, url + "/release-permits", req, "picker", 201)
    from edge import cleanup

    cleanup.stage(env.edge, permit, env.keys)
    hold = post(
        warehouse,
        url + "/holds",
        dict(
            expected_version=2,
            action="HOLD",
            hold_id=None,
            reason="争议",
            review_at=utc(now() + timedelta(days=1)),
        ),
        "both",
    )
    assert hold["frozen"]
    with pytest.raises(ConnectionError):
        cleanup.finish(env.edge, eid, lambda _: (_ for _ in ()).throw(ConnectionError()))
    ack = cleanup.confirm_body(permit, req["manifest_sha256"])
    post(warehouse, "release-permits/" + permit["permit_id"] + "/confirm", ack, "picker", 409)
    with transaction(env.edge) as c:
        assert all(
            (env.root / a[0]).exists()
            for a in c.execute("select rel_path from local_asset where evidence_id=?", (eid,))
        )
    assert all(env.storage.path(o["object_ref"], o["version_id"]).exists() for o in assets)


def test_D20_signed_rebind(warehouse):
    env, h = warehouse
    eid, req, assets = shipment(warehouse)
    from tests.test_service import order, push

    target = order("rebind")
    assert push(h, env, target).is_success
    with psycopg.connect(env.owner) as c:
        grant = key()
        c.execute(
            "insert into ship_p1.access_grant values('DEMO',%s,'reviewer',null,%s,'VIEW','1','{}',clock_timestamp()+interval '1 hour',null)",
            (grant, assets[0]["asset_id"]),
        )
    ev = "evidence/" + eid
    old = get(warehouse, ev)
    binding = dict(
        evidence_version=2,
        from_mapping_version=1,
        to_order_id=target["order_id"],
        to_package_id=target["packages"][0]["package_id"],
        to_return_id=None,
        reason="更正原箱",
    )
    task = post(warehouse, ev + "/binding-requests", binding, "lead", 201)
    assert get(warehouse, "binding-requests", "both")["items"][0] == task
    get(warehouse, "binding-requests", "reviewerB", 403)
    op = "binding-requests/" + task["binding_request_id"] + "/resolution"
    body = dict(request_version=1, expected_evidence_version=2, action="ACCEPT", reason="核对无误")
    post(warehouse, op, body, "lead", 403)
    assert post(warehouse, op, body, "both")["mapping_version"] == 2
    post(warehouse, op, body, "both", 409)
    result = get(warehouse, ev)
    assert result["version"] == 3 and result["receipt"] == old["receipt"]
    with env.app.state.db.transaction("DEMO") as c:
        assert c.execute("select revoked_at from access_grant where grant_id=%s", (grant,)).fetchone()[
            "revoked_at"
        ]
        assert c.execute("select count(*) n from binding where evidence_id=%s", (eid,)).fetchone()["n"] == 2
    from edge.verify import verify

    with transaction(env.edge) as c:
        m = json.loads(
            c.execute("select body from sealed_manifest where evidence_id=?", (eid,)).fetchone()[0]
        )
    assert verify(result["receipt"], m, "DEMO", assets, env.keys)


def test_D19_crash_and_partial_cleanup(warehouse, tmp_path):
    import subprocess
    import sys

    from core.common import Problem
    from edge import cleanup
    from edge.reconcile import recover

    env, h = warehouse
    eid, req, assets = shipment(warehouse)
    allow(env, eid)
    req["asset_ids"] = req["asset_ids"][:4]
    uri = "evidence/" + eid + "/release-permits"
    permit = post(warehouse, uri, req, "picker", 201)
    with cleanup.reader(env.edge, eid, env.boot), pytest.raises(Problem):
        cleanup.stage(env.edge, permit, env.keys)
    from base64 import b64encode

    bundle = tmp_path / "params.json"
    bundle.write_text(
        json.dumps(
            [
                str(env.edge),
                permit,
                {k: b64encode(v.public_bytes_raw()).decode() for k, v in env.keys.items()},
            ]
        )
    )
    command = """import json,sys,os
from pathlib import Path
from base64 import b64decode
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from edge.cleanup import stage
db,p,keys=json.loads(Path(sys.argv[1]).read_text())
stage(Path(db),p,{k:Ed25519PublicKey.from_public_bytes(b64decode(v)) for k,v in keys.items()},lambda n:os._exit(86) if n==2 else None)
"""
    assert subprocess.run([sys.executable, "-c", command, str(bundle)], timeout=25).returncode == 86
    moved = len(list(env.root.rglob("*.stage-" + permit["cleanup_batch"])))
    assert moved == 2
    restored = recover(env.edge, env.boot, env.keys)
    assert any(i["reason"] == "CLEANUP_RESTORED" for i in restored)
    assert post(warehouse, uri, req, "picker", 201) == permit
    # A cancelled attempt cannot be resurrected locally. Expire it before another run.
    with psycopg.connect(env.owner) as c:
        c.execute(
            "update ship_p1.release_permit set expires_at=clock_timestamp() where permit_id=%s",
            (permit["permit_id"],),
        )
    post(warehouse, uri, req, "picker", 409)
    req["cleanup_batch"] = key()
    p = post(warehouse, uri, req, "picker", 201)
    cleanup.stage(env.edge, p, env.keys)
    with pytest.raises(Problem), cleanup.reader(env.edge, eid, env.boot):
        pass

    def send(b):
        return post(warehouse, "release-permits/" + p["permit_id"] + "/confirm", b, "picker")

    class PowerLoss(BaseException):
        pass

    def stop(_):
        raise PowerLoss()

    with pytest.raises(PowerLoss):
        cleanup.finish(env.edge, eid, send, stop)
    issues = recover(env.edge, env.boot, env.keys, lambda e, b: send(b))
    assert [i["reason"] for i in issues if i["evidence_id"] == eid] == ["CLEANUP_FINISHED"]
    assert not [i for i in recover(env.edge, env.boot, env.keys) if i["evidence_id"] == eid]
    with transaction(env.edge) as c:
        assert c.execute("select sum(bytes) from released_copy where evidence_id=?", (eid,)).fetchone()[
            0
        ] == sum(o["bytes"] for o in assets[:4])
        rows = c.execute(
            "select rel_path from local_asset where evidence_id=? order by seq", (eid,)
        ).fetchall()
        assert [(env.root / r[0]).is_file() for r in rows] == [False] * 4 + [True] * 3
        save(
            "cleanup",
            dict(
                evidence_id=eid,
                staged_at_interruption=moved,
                restored=restored,
                restarted=issues,
                ledger=[
                    dict(a)
                    for a in c.execute("select batch,state from cleanup_intent where evidence_id=?", (eid,))
                ],
                released_bytes=c.execute(
                    "select sum(bytes) from released_copy where evidence_id=?", (eid,)
                ).fetchone()[0],
                remaining=[(env.root / r[0]).is_file() for r in rows],
            ),
        )
        (env.root / rows[-1][0]).rename(tmp_path / "missing.json")
    assert any(
        i["reason"] == "MISSING" and i["evidence_id"] == eid for i in recover(env.edge, env.boot, env.keys)
    )


def test_D19_expiry_and_read_lease(warehouse):
    env, h = warehouse
    eid, req, assets = shipment(warehouse)
    allow(env, eid)
    url = "evidence/" + eid + "/release-permits"
    gid = key()
    with psycopg.connect(env.owner) as c:
        c.execute(
            "insert into ship_p1.access_grant values('DEMO',%s,'reviewer',null,%s,'VIEW','1','{}',clock_timestamp()+interval '1 hour',null)",
            (gid, assets[0]["asset_id"]),
        )
        c.execute(
            "insert into ship_p1.read_lease values('DEMO',%s,%s,clock_timestamp()+interval '1 hour',null)",
            (key(), gid),
        )
    post(warehouse, url, req, "picker", 409)
    with psycopg.connect(env.owner) as c:
        c.execute("update ship_p1.read_lease set closed_at=clock_timestamp() where grant_id=%s", (gid,))
    p = post(warehouse, url, req, "picker", 201)
    from edge.cleanup import confirm_body

    op = "release-permits/" + p["permit_id"] + "/confirm"
    b = confirm_body(p, req["manifest_sha256"])
    idem = key()
    assert post(warehouse, op, b, "picker", 200, idem)["expires_at"] == p["expires_at"]
    path = env.storage.path(assets[0]["object_ref"], assets[0]["version_id"])
    orig = path.read_bytes()
    try:
        path.write_bytes(b"changed")
        post(warehouse, op, b, "picker", 409, idem)
    finally:
        path.write_bytes(orig)
    with psycopg.connect(env.owner) as c:
        c.execute(
            "update ship_p1.release_permit set expires_at=clock_timestamp() where permit_id=%s",
            (p["permit_id"],),
        )
    post(warehouse, op, b, "picker", 409, idem)


def test_D19_freeze_after_confirmation(warehouse):
    from core.common import Problem
    from edge import cleanup

    env, h = warehouse
    eid, req, assets = shipment(warehouse)
    allow(env, eid)
    uri = "evidence/" + eid
    p = post(warehouse, uri + "/release-permits", req, "picker", 201)
    cleanup.stage(env.edge, p, env.keys)

    def fresh(body):
        resp = h.post(
            "/v1/release-permits/" + p["permit_id"] + "/confirm",
            json=body,
            headers=env.headers("picker", key(), "ST-03"),
        )
        if resp.status_code == 409:
            raise Problem(409, resp.json()["code"])
        assert resp.is_success
        return resp.json()

    def freeze(_):
        assert post(
            warehouse,
            uri + "/holds",
            dict(
                expected_version=2,
                action="HOLD",
                hold_id=None,
                reason="确认后争议",
                review_at=utc(now() + timedelta(days=1)),
            ),
            "both",
        )["frozen"]

    with pytest.raises(Problem):
        cleanup.finish(env.edge, eid, fresh, freeze)
    with transaction(env.edge) as c:
        assert all(
            (env.root / row[0]).is_file()
            for row in c.execute("select rel_path from local_asset where evidence_id=?", (eid,))
        )
        assert not c.execute("select 1 from released_copy where evidence_id=?", (eid,)).fetchone()
    assert all(env.storage.path(a["object_ref"], a["version_id"]).is_file() for a in assets)


def test_D20_unbound_and_stale(history):
    b = read("09")["unclaimed"]
    res = historic(history, b)
    assert res.is_success, res.text
    eid = b["manifest"]["evidence_id"]
    assert eid in [v["evidence_id"] for v in get(history, "evidence?status=UNBOUND", "lead")["items"]]
    assert not get(history, "evidence?status=UNBOUND", "reviewerB")["items"]
    req = dict(
        evidence_version=1,
        from_mapping_version=None,
        to_order_id="O-2601",
        to_package_id="P-01",
        to_return_id="R-01",
        reason="查实破损面单",
    )
    url = f"evidence/{eid}/binding-requests"
    task = post(history, url, req, "lead", 201)
    post(history, url, req, "lead", 409)
    resolve = dict(request_version=1, expected_evidence_version=1, action="ACCEPT", reason="确认")
    with psycopg.connect(history[0].owner) as c:
        exp = key()
        delivery = key()
        grant = key()
        c.execute(
            "insert into ship_p1.export_job values('DEMO',%s,'R-01',1,1,%s,'{}','INTERNAL','PREVIEW_ONLY',null,null,null,'[]')",
            (exp, key()),
        )
        c.execute(
            "insert into ship_p1.delivery values('DEMO',%s,%s,'r1',now(),'{}',false)", (delivery, exp)
        )
        c.execute(
            "insert into ship_p1.access_grant values('DEMO',%s,'reviewer',%s,null,'DOWNLOAD','1','{}',now()+interval '1 hour',null)",
            (grant, exp),
        )

    def process(t, action="ACCEPT"):
        return post(
            history,
            "binding-requests/" + t["binding_request_id"] + "/resolution",
            dict(resolve, action=action),
            "both",
        )

    assert process(task)["status"] == "STALE"
    assert process(post(history, url, req, "lead", 201), "REJECT")["status"] == "REJECTED"
    updated = process(post(history, url, req, "lead", 201))
    assert updated["mapping_version"] == 1 and updated["affected_exports"] == [exp]
    with history[0].app.state.db.transaction("DEMO") as c:
        save(
            "binding",
            dict(
                result=updated,
                export=c.execute(
                    "select status,export_id from export_job where export_id=%s", (exp,)
                ).fetchone(),
                delivery=c.execute(
                    "select delivery_id,correction_due from delivery where delivery_id=%s", (delivery,)
                ).fetchone(),
                grant=c.execute(
                    "select grant_id,revoked_at from access_grant where grant_id=%s", (grant,)
                ).fetchone(),
            ),
        )
        assert c.execute(
            "select correction_due from delivery where delivery_id=%s", (delivery,)
        ).fetchone()["correction_due"]
        assert (
            c.execute("select status from export_job where export_id=%s", (exp,)).fetchone()["status"]
            == "REVOKED"
        )
        assert c.execute("select revoked_at from access_grant where grant_id=%s", (grant,)).fetchone()[
            "revoked_at"
        ]


def test_D21_cancelled_and_refund_only(history):
    line = history
    env, http = line
    from tests.test_returns import change

    b, r = case(line, "disposal")
    from copy import deepcopy

    from core.common import digest

    packet = deepcopy(read("02")["exchanges"][8]["body"])
    m = packet["manifest"]
    m.update(
        session_id=key(), evidence_id=key(), local_ticket_id="late-1", scan_value=b["expected_tracking"][0]
    )
    m["assets"][0]["asset_id"] = key()
    with psycopg.connect(env.owner) as c:
        pkg_row = c.execute(
            "select package_id from ship_p1.parcel where order_id=%s", (b["order_id"],)
        ).fetchone()
        assert pkg_row is not None
        pkg = pkg_row[0]
    packet.update(
        order_id=b["order_id"], return_id=b["return_id"], package_id=pkg, manifest_sha256=digest(m)
    )
    assert historic(line, packet).is_success
    assert change(http, env, b, "CANCEL").is_success
    held = post(
        line,
        "custody",
        dict(
            local_ticket_id="late-1",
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
        save("custody", dict(task=task, receipt=held))
    assert held["work_id"] and get(line, "returns/" + r["return_id"])["status"] == "CANCELLED"
    b = create("noPhysical", http, env)
    r = submit(http, env, dict(b, kind="REFUND_ONLY", expected_tracking=[])).json()
    assert r["active_receipts"] == r["inspection_ids"] == [] and r["status"] == "IN_REVIEW"


def test_D21_offline_queue(tmp_path):
    from edge import intake
    from edge.db import SQL, connect, migrate

    db = tmp_path / "edge.db"
    migrate(db)
    with connect(db) as c:
        c.executescript((SQL / "evidence.sql").read_text("utf8"))
    ticket = intake.capture(db, "BOX-RET-L", "rack-3", "H-2")
    with pytest.raises(ConnectionError):
        intake.flush(db, ticket, lambda *a: (_ for _ in ()).throw(ConnectionError()))
    seen = []

    def send(path, body, idem):
        seen.append((path, body, idem))
        if path.endswith("receipts"):
            return dict(intake_id=key(), case_version=2)
        return {"ok": True}

    intake.enqueue(
        db,
        ticket,
        "RC-1",
        dict(case_version=1, evidence_id=key(), mapping_version=1),
        dict(input_version=1, weight_version=2, asset_ids=[key()]),
    )
    intake.flush(db, ticket, send)
    intake.flush(db, ticket, send)
    assert [a[0] for a in seen] == ["custody", "returns/RC-1/receipts", "returns/RC-1/inspections"]
    assert seen[-1][1]["case_version"] == 2 and seen[-1][1]["intake_id"]


def test_D24_race_same_version(env, http):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    b, r = case((env, http), "race24")
    gate = Barrier(2)

    def decide(who):
        gate.wait(timeout=5)
        return http.post(
            "/v1/returns/" + b["return_id"] + "/reviews",
            headers=env.headers(who, key()),
            json=dict(
                action="REQUEST_INFO" if who == "reviewer" else "ESCALATE",
                reason="并发测试",
                case_version=1,
                eval_id=r["latest_eval"]["eval_id"],
                evidence_ids=[],
            ),
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(decide, ["reviewer", "lead"])) == [200, 409]
    with env.app.state.db.transaction("DEMO") as c:
        assert (
            c.execute(
                "select count(*) n from case_action where return_id=%s", (b["return_id"],)
            ).fetchone()["n"]
            == 1
        )


def test_D24_approved_sandbox_decision(warehouse):
    # Standalone approved simulation: one pristine shipment and zero physical return required.
    env, h = warehouse
    from tests.test_service import order, push

    target = order("approval", tracking="APP-24")
    target["packages"][0]["lines"][0]["quantity"] = 1
    assert push(h, env, target).is_success
    eid, _, _ = shipment(warehouse)
    p = target["packages"][0]
    body = dict(
        evidence_version=2,
        from_mapping_version=1,
        to_order_id=target["order_id"],
        to_package_id=p["package_id"],
        to_return_id=None,
        reason="测试",
    )
    task = post(warehouse, "evidence/" + eid + "/binding-requests", body, "lead", 201)
    post(
        warehouse,
        "binding-requests/" + task["binding_request_id"] + "/resolution",
        dict(request_version=1, expected_evidence_version=2, action="ACCEPT", reason="核对"),
        "both",
    )
    from psycopg.types.json import Jsonb

    cfg = dict(read("03"), production_enabled=True, allowed_actions=["MANUAL_REVIEW", "AUTO_APPROVE"])
    with psycopg.connect(env.owner) as c:
        c.execute("update ship_p1.policy set active_to=now() where tenant_id='DEMO' and active_to is null")
        c.execute(
            "insert into ship_p1.policy(tenant_id,policy_id,kind,body,active_from,approval_ref) values('DEMO','simulated-approve','RISK',%s,now(),'simulation')",
            (Jsonb(cfg),),
        )
    b = dict(
        read("02")["exchanges"][7]["body"],
        return_id="R-approved",
        external_return_no="EXT-approval",
        event_id=key(),
        order_id=target["order_id"],
        kind="REFUND_ONLY",
        expected_tracking=[],
        deadline_at=utc(now() + timedelta(hours=6)),
        lines=[dict(package_line_id=p["lines"][0]["package_line_id"], quantity=1)],
    )
    r = post(warehouse, "returns", b, "adapter", 201)
    assert r["latest_eval"]["decision"] == "AUTO_APPROVE", r["latest_eval"]
    data = dict(
        case_version=1,
        action="APPROVE",
        eval_id=r["latest_eval"]["eval_id"],
        reason="测试意见",
        evidence_ids=[eid],
    )
    post(warehouse, "returns/R-approved/reviews", data, "reviewer", 403)
    assert post(warehouse, "returns/R-approved/reviews", data, "lead")["status"] == "DECIDED"
    assert balance(env, b) == (1, 1, 0)
    result = dict(
        case_version=2,
        round_no=1,
        source="AUTHORIZED_INTERNAL",
        reference="SIM-CLOSE-1",
        occurred_at=utc(now()),
        outcome_code="CLOSE",
    )
    assert post(warehouse, "returns/R-approved/outcomes", result, "both")["status"] == "CLOSED"
    assert balance(env, b) == (1, 0, 0)


def test_D23_facts_two_people(history):
    # Isolated case and keys even when the rest of this file is skipped.
    from copy import deepcopy

    import psycopg

    from core.common import digest

    line = history
    env, h = line
    b, r = case(line, "fact24")
    m = deepcopy(read("02")["exchanges"][8]["body"]["manifest"])
    m.update(
        session_id=key(), evidence_id=key(), local_ticket_id="T-fact", scan_value=b["expected_tracking"][0]
    )
    m["assets"][0]["asset_id"] = key()
    with psycopg.connect(env.owner) as c:
        pkg_row = c.execute(
            "select package_id from ship_p1.parcel where order_id=%s", (b["order_id"],)
        ).fetchone()
        assert pkg_row is not None
        pkg = pkg_row[0]
    evidence = dict(
        read("02")["exchanges"][8]["body"],
        order_id=b["order_id"],
        return_id=b["return_id"],
        package_id=pkg,
        manifest=m,
        manifest_sha256=digest(m),
    )
    assert historic(line, evidence).is_success
    path = "returns/" + b["return_id"]
    receipt = dict(
        read("02")["exchanges"][14]["body"],
        evidence_id=m["evidence_id"],
        local_ticket_id=m["local_ticket_id"],
    )
    intake = post(line, path + "/receipts", receipt, "receiver", 201)
    ns = dict(
        read("02")["exchanges"][15]["body"],
        intake_id=intake["intake_id"],
        evidence_id=m["evidence_id"],
        asset_ids=[m["assets"][0]["asset_id"]],
        observed_tracking="WRONG24",
    )
    post(line, path + "/inspections", ns, "receiver", 202)
    f = dict(
        case_version=3,
        action="RECORD",
        fact_id=None,
        code="T01",
        evidence_ids=[m["evidence_id"]],
        source_ref="comparison",
        reason="人工核实全部有效号码且已排除换号",
        lines=[],
    )
    x = post(line, path + "/facts", f, "reviewer", 201)
    assert get(line, path)["latest_eval"]["final_risk_score"] == 0
    f.update(case_version=4, action="CONFIRM", fact_id=x["fact_id"])
    post(line, path + "/facts", f, "reviewer", 403)
    post(line, path + "/facts", f, "lead", 201)
    result = get(line, path)["latest_eval"]
    save("confirmed", result)
    assert result["decision"] == "MANUAL_REVIEW" and result["final_risk_score"] == 40
    post(line, path + "/facts", dict(f, action="VOID", case_version=5), "lead", 201)
    assert get(line, path)["latest_eval"]["final_risk_score"] == 0
    # Another disputed number was confirmed. A corrected observation replaces its basis.
    second = post(
        line, path + "/facts", dict(f, action="RECORD", case_version=6, fact_id=None), "reviewer", 201
    )
    post(line, path + "/facts", dict(f, case_version=7, fact_id=second["fact_id"]), "lead", 201)
    assert get(line, path)["latest_eval"]["final_risk_score"] == 40
    post(
        line,
        path + "/inspections",
        dict(ns, input_version=2, case_version=8, observed_tracking=b["expected_tracking"][0]),
        "receiver",
        202,
    )
    after = get(line, path)["latest_eval"]
    save("corrected", after)
    assert (
        after["final_risk_score"] == 0
        and not after["fact_ids"]
        and "IDENTITY_CONFLICT" not in after["reason_codes"]
    )


def test_D20_reassignment_invalidates_intake(history):
    env, h = history
    from copy import deepcopy

    from core.common import digest
    from worker.reevaluate import drain

    first, r = case(history, "origin")
    other, _ = case(history, "replacement")
    with psycopg.connect(env.owner) as c:
        packages = []
        for a in [first, other]:
            pkg_row = c.execute(
                "select package_id from ship_p1.parcel where order_id=%s", (a["order_id"],)
            ).fetchone()
            assert pkg_row is not None
            packages.append(pkg_row[0])
    base = read("02")["exchanges"]
    m = deepcopy(base[8]["body"]["manifest"])
    m.update(
        session_id=key(),
        evidence_id=key(),
        local_ticket_id="T-reassign",
        scan_value=first["expected_tracking"][0],
    )
    m["assets"][0]["asset_id"] = key()
    evidence = dict(
        base[8]["body"],
        order_id=first["order_id"],
        return_id=first["return_id"],
        package_id=packages[0],
        manifest=m,
        manifest_sha256=digest(m),
    )
    assert historic(history, evidence).is_success
    eid = m["evidence_id"]
    rid = first["return_id"]
    url = "returns/" + rid
    ack = dict(base[14]["body"], evidence_id=eid, local_ticket_id=m["local_ticket_id"])
    post(history, "returns/" + other["return_id"] + "/receipts", ack, "receiver", 409)
    result = post(history, url + "/receipts", ack, "receiver", 201)
    inspection = dict(
        base[15]["body"],
        intake_id=result["intake_id"],
        evidence_id=eid,
        asset_ids=[m["assets"][0]["asset_id"]],
    )
    out = post(history, url + "/inspections", inspection, "receiver", 202)
    before = get(history, url)["latest_eval"]["eval_id"]
    req = dict(
        evidence_version=1,
        from_mapping_version=1,
        to_order_id=other["order_id"],
        to_package_id=packages[1],
        to_return_id=other["return_id"],
        reason="合单后改正",
    )
    t = post(history, "evidence/" + eid + "/binding-requests", req, "lead", 201)
    post(
        history,
        "binding-requests/" + t["binding_request_id"] + "/resolution",
        dict(action="ACCEPT", expected_evidence_version=1, request_version=1, reason="复核"),
        "both",
    )
    state = get(history, url)
    assert state["active_receipts"] == [] and state["latest_eval"] is None
    assert get(history, "inspections/" + out["inspect_id"]) == out
    assert drain(env.dsns["worker"], "DEMO") >= 2
    assert get(history, url)["latest_eval"]["eval_id"] != before
    assert (
        post(
            history,
            "returns/" + other["return_id"] + "/receipts",
            dict(ack, case_version=2, mapping_version=2),
            "receiver",
            201,
        )["case_version"]
        == 3
    )


def test_D24_reject_wrong_scope(env, http):
    b, r = case((env, http), "scope24")
    op = "returns/" + b["return_id"] + "/reviews"
    body = dict(
        action="CANCEL", eval_id=r["latest_eval"]["eval_id"], reason="撤销", case_version=1, evidence_ids=[]
    )
    post((env, http), op, body, "reviewerB", 404)
    assert balance(env, b) == (1, 1, 0)
    post((env, http), op, dict(body, evidence_ids=[key()]), "reviewer", 409)
    assert get((env, http), "returns/" + b["return_id"])["version"] == 1


def test_D19_station_recycles_selected_only(warehouse):
    from core.common import Problem
    from edge.cleanup import ReleaseClient
    from edge.reconcile import recover

    env, h = warehouse
    eid, request, assets = shipment(warehouse)
    client = ReleaseClient(env.edge, h, lambda idem=None: env.headers("picker", idem, "ST-03"), env.keys)
    group = request["asset_ids"][:2]
    with pytest.raises(Problem) as denied:
        client.recycle(eid, group, key())
    assert denied.value.code == "RETENTION_REQUIRED"
    allow(env, eid)
    with transaction(env.edge) as c:
        before = {
            r[0]: env.root / r[1]
            for r in c.execute("select asset_id,rel_path from local_asset where evidence_id=?", (eid,))
        }
    batch = key()
    assert client.recycle(eid, group, batch) == sum(a["bytes"] for a in assets if a["asset_id"] in group)
    with pytest.raises(Problem):
        client.recycle(eid, group, batch)
    assert all(p.is_file() == (aid not in group) for aid, p in before.items())
    assert not [x for x in recover(env.edge, env.boot, env.keys, client.confirm) if x["evidence_id"] == eid]
    assert all(env.storage.path(a["object_ref"], a["version_id"]).is_file() for a in assets)
    save(
        "release",
        dict(
            batch=batch,
            evidence_id=eid,
            selected=group,
            kept=[aid for aid, p in before.items() if p.is_file()],
            remote=len(assets),
        ),
    )

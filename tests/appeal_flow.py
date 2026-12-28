"""H04/H05 with isolated HTTP, PostgreSQL, SQLite, actual local recording and the mock recipient."""

import json
import os
from hashlib import sha256
from pathlib import Path

import httpx
import pytest

from lab.cluster import temporary
from lab.replay import read
from lab.runtime import laboratory
from lab.server import serve
from pilot import appeal as flow
from pilot import appeal_api as api
from pilot import appeal_pack as pack
from pilot.verify_report import verify
from tests.test_delivery30 import complete
from tests.test_service import key
from tests.test_workflow24 import post

DEST = Path(os.environ.get("APPEAL_REPORT", "artifacts/appeal")) / "flow"
FULL = "DEMO-FULL"
REFUND = "DEMO-REFUND"
GAP = "DEMO-GAP"


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    with (
        temporary() as pg,
        laboratory(pg, tmp_path_factory.mktemp("appeals"), pilot=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=40) as h,
    ):
        post((env, h), "orders/events", read("02")["exchanges"][0]["body"], "adapter")
        yield env, h


@pytest.fixture
def lab(server):
    with flow.database(server[0]) as db:
        for name in ("request", "reader", "permit", "artifact", "event", "dossier", "receipt"):
            db.execute("delete from " + name)
    return server


def get(lab, cid=FULL, path="state", who="lead", status=200):
    env, h = lab
    r = h.get("/appeal/" + path, params=dict(case_id=cid), headers=env.headers(who))
    assert r.status_code == status, r.text[:430]
    return r.json()


def act(lab, action, cid=FULL, who="lead", status=200, revision=None, idem=None, path="actions", **data):
    env, h = lab
    if revision is None:
        revision = get(lab, cid)["revision"]
    if action == "APPROVE" and "reviewed_sha256" not in data:
        data["reviewed_sha256"] = get(lab, cid)["zip_sha256"] or "0" * 64
    b = dict(case_id=cid, revision=revision, **data)
    if action:
        b["action"] = action
    r = h.post("/appeal/" + path, json=b, headers=env.headers(who, idem or key()))
    assert r.status_code == status, (action, r.text[:490])
    return r.json()


def build(lab, cid=FULL, platform="SIM", **changes):
    return act(lab, "BUILD", cid, platform=platform, **{**flow.DEFAULT, **changes})


def approve(lab, cid=FULL, platform="SIM"):
    st = build(lab, cid, platform)
    assert not st["issues"], st["issues"]
    assert act(lab, "REQUEST", cid)["status"] == "PENDING"
    return act(lab, "APPROVE", cid, who="both")


def grant(lab, cid=FULL, name="submission.zip", **kw):
    return act(lab, None, cid, path="grant", name=name, **kw)


def fetch(lab, permit, who="lead", span=None):
    env, h = lab
    hdr = env.headers(who)
    if span:
        hdr["Range"] = span
    return h.get("/appeal/download/" + permit["token"], headers=hdr)


def save(name, data):
    DEST.mkdir(parents=True, exist_ok=True)
    (DEST / name).write_bytes(
        data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False, indent=2).encode()
    )


def test_A01_business_case_from_local_seal(lab):
    env, h = lab
    case, req, assets = complete(lab)
    cid = "CASE/" + case["return_id"]
    assert cid in [x["id"] for x in get(lab, path="cases")["cases"]]
    draft = build(lab, cid)
    assert draft["spec"]["ship_g"] == 1800 and draft["spec"]["refund_only"]
    assert draft["clips"]["ship"]["frames"] > 1 and draft["frames"][2] is None
    assert not draft["issues"], draft["issues"]
    act(lab, "REQUEST", cid)
    act(lab, "APPROVE", cid, who="both")
    lease = grant(lab, cid)
    assert fetch(lab, lease, span="bytes=0-31").status_code == 206
    assert act(lab, "SUBMIT", cid, scenario="NORMAL")["receipt"]["id"]
    proof = get(lab, cid, "report")
    assert verify(proof, draft["fingerprint"])
    assert proof["report"]["state"]["mapping"]["ship"]["asset_id"] in [o["asset_id"] for o in assets]
    save("case.json", proof)
    post(
        lab,
        "evidence/" + req["evidence_ids"][0] + "/holds",
        dict(
            expected_version=2,
            action="HOLD",
            hold_id=None,
            reason="复核",
            review_at="2099-01-01T00:00:00.000Z",
        ),
        "both",
    )
    assert fetch(lab, lease, span="bytes=32-").status_code == 409
    assert get(lab, cid)["status"] == "CORRECTION"
    assert fetch(lab, lease).status_code == 404
    assert act(lab, "CORRECT", cid)["previous"].startswith("ACK-")


def test_A02_full_lifecycle_ack_correction_and_replay(lab):
    st = approve(lab)
    assert st["requester"] == "lead" and st["approver"] == "both"
    grant(lab, who="both", status=403)
    lease = grant(lab)
    assert fetch(lab, lease, "both").status_code == 404
    response = fetch(lab, lease)
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    raw = response.content
    meta = pack.verify(raw, st["fingerprint"])
    assert meta["sha256"] == st["zip_sha256"]
    assert fetch(lab, lease, span="bytes=-48").content == raw[-48:]
    assert fetch(lab, lease, span="bytes=5-4").status_code == 416
    assert act(lab, "SUBMIT", scenario="REJECTED")["status"] == "APPROVED"
    token = key()
    first = act(lab, "SUBMIT", scenario="LOST_ACK", idem=token)
    assert first["status"] == "UNCERTAIN" and not first["receipt"]
    assert first == act(lab, "SUBMIT", scenario="LOST_ACK", idem=token, revision=first["revision"] - 1)
    act(lab, "SUBMIT", scenario="NORMAL", status=409)
    ack = act(lab, "RECONCILE")["receipt"]
    assert pack.verify_receipt(ack, meta, st["receiver_fingerprint"])
    save("initial.zip", raw)
    save("initial.json", ack)
    assert act(lab, "REVOKE")["status"] == "CORRECTION"
    assert fetch(lab, lease).status_code == 404
    prior = act(lab, "CORRECT")["previous"]
    assert prior.startswith("ACK-")
    revised = approve(lab, platform="IMAGES")
    assert revised["reference"] != st["reference"] and len(revised["deliver"]) == 4
    for row in revised["deliver"]:
        data = fetch(lab, grant(lab, name=row["name"])).content
        assert sha256(data).hexdigest() == row["sha256"] and data.startswith(b"\x89PNG")
    grant(lab, status=404)
    new = act(lab, "SUBMIT", scenario="NORMAL")
    assert new["receipt"]["previous"] == prior
    report = get(lab, path="report")
    assert verify(report, st["fingerprint"]) == report["sha256"]
    save("report.json", report)


@pytest.mark.parametrize(
    "cid,platform,issue",
    [
        (GAP, "SIM", True),
        (REFUND, "IMAGES", False),
        (FULL, "TAOBAO", True),
        (FULL, "DOUDIAN", True),
        (FULL, "PDD", True),
    ],
)
def test_A03_unavailable_rules_and_refund(lab, cid, platform, issue):
    st = build(lab, cid, platform)
    assert bool(st["issues"]) == issue and st["preview"]
    assert bool(st["deliver"]) != issue
    if issue:
        act(lab, "REQUEST", cid, status=409)
    else:
        assert len(st["deliver"]) == 3 and st["spec"]["refund_only"]
        act(lab, "REQUEST", cid)
    if cid != FULL:
        assert not any(x["name"].startswith("return") for x in st["files"])
        act(lab, "START", cid, path="reading", participant=1, status=409)


def test_A04_both_station_recordings_and_mapping_refresh(tmp_path):
    from datetime import timedelta

    from core.common import now, utc
    from tests.p3_runtime import intake_return
    from tests.test_service import order, push
    from tests.test_workflow24 import shipment

    with (
        temporary() as pg,
        laboratory(pg, tmp_path, pilot=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=40) as h,
    ):
        line = env, h
        xs = read("02")["exchanges"]
        post(line, "orders/events", xs[0]["body"], "adapter")
        eid, _, _ = shipment(line)
        rid = post(
            line, "returns", dict(xs[7]["body"], deadline_at=utc(now() + timedelta(days=1))), "adapter", 201
        )["return_id"]
        incoming = intake_return(line, rid)
        cid = "CASE/" + rid
        st = approve(line, cid)
        assert set(st["clips"]) == {"ship", "return"} and st["spec"]["comparable"]
        assert st["spec"]["ship_g"] == 1800 and st["spec"]["return_g"] == 2100
        permit = grant(line, cid)
        bundle = fetch(line, permit).content
        meta = pack.verify(bundle, st["fingerprint"])
        assert len(meta["files"]) == 7
        final = act(line, "SUBMIT", cid, scenario="NORMAL")
        proof = get(line, cid, "report")
        mapping = proof["report"]["state"]["mapping"]
        assert (
            mapping["ship"]["evidence_id"] == eid
            and mapping["return"]["evidence_id"] == incoming["evidence_id"]
        )
        assert pack.verify_receipt(final["receipt"], meta, st["receiver_fingerprint"])
        save("dual.json", proof)
        save("dual.zip", bundle)
        save("dual-receipt.json", final["receipt"])
        target = order("h05-rebind")
        assert push(h, env, target).is_success
        task = post(
            line,
            "evidence/" + eid + "/binding-requests",
            dict(
                evidence_version=2,
                from_mapping_version=1,
                to_order_id=target["order_id"],
                to_package_id=target["packages"][0]["package_id"],
                to_return_id=None,
                reason="交付后重新核对原箱",
            ),
            "lead",
            201,
        )
        changed = post(
            line,
            "binding-requests/" + task["binding_request_id"] + "/resolution",
            dict(request_version=1, expected_evidence_version=2, action="ACCEPT", reason="更正归属"),
            "both",
        )
        assert changed["mapping_version"] == 2
        assert fetch(line, permit, span="bytes=300-").status_code == 409
        assert get(line, cid)["status"] == "CORRECTION"
        save("reassigned.json", get(line, cid, "report"))


def test_A05_contract_and_access(lab):
    env, h = lab
    doc = json.loads(Path("contracts/appeal.json").read_bytes())
    routes = {
        v + " " + r.path
        for r in env.app.routes
        if getattr(r, "path", "").startswith("/appeal/")
        for v in r.methods
    }
    assert routes == set(doc["routes"])
    assert doc["format"] == flow.FORMAT
    assert {k: set(v) for k, v in doc["actions"].items()} == api.FIELDS
    assert {k: set(v) for k, v in doc["reading"].items()} == api.QUIZ
    assert h.get("/appeal/cases").status_code == 401
    for path in ("cases", "state", "report"):
        get(lab, path=path, who="reviewer", status=403)
    get(lab, "CASE/NO-CASE", status=404)
    assert get(lab)["production_open"] is False
    build(lab, who="picker", status=403)


@pytest.mark.parametrize(
    "override",
    [
        {"revision": False},
        {"revision": -1},
        {"positions": [20, 20, 35]},
        {"positions": [70, 15, 40]},
        {"positions": [10, 90, 101]},
        {"positions": [0, 90, False]},
        {"positions": [10, 90]},
        {"x": 101},
        {"y": -1},
        {"mark": "FREE"},
        {"mask": "OFF"},
        {"compact": 0},
        {"platform": "URL"},
        {"note": "未核实说明"},
        {"raw_path": "any"},
        {"ship_g": 10},
        {"production_open": True},
    ],
)
def test_A06_fields_and_limits(lab, override):
    env, h = lab
    b = dict(action="BUILD", case_id=FULL, revision=0, platform="SIM", **flow.DEFAULT)
    r = h.post("/appeal/actions", headers=env.headers("lead", key()), json={**b, **override})
    assert r.status_code == 422 and get(lab)["revision"] == 0


def test_A07_independent_approval_build_lock_and_stale(lab):
    token = key()
    x = build(lab, idem=token)
    assert x == build(lab, idem=token, revision=0)
    assert build(lab, mask="STRICT", idem=token, status=409)["code"] == "KEY_REUSED"
    assert act(lab, "REQUEST", revision=0, status=409)["code"] == "STALE_REVISION"
    request = act(lab, "REQUEST")
    build(lab, status=409)
    assert act(lab, "APPROVE", status=403)["code"] == "INDEPENDENT_APPROVAL"
    assert act(lab, "REJECT", who="both")["status"] == "PREVIEW"
    assert build(lab, mark="SEAL", compact=True)["reference"] != x["reference"]
    act(lab, "APPROVE", who="both", revision=request["revision"], status=409)


def quiz(lab, action, n=1, **kw):
    return act(lab, action, path="reading", participant=n, **kw)


def answer(lab, token, n=1, **kw):
    return quiz(lab, "ANSWER", n, **dict(dict(token=token, topic="WEIGHT", delta=350, basis="NET"), **kw))


def test_A08_reading_timing_and_distinct_scores(lab, monkeypatch):
    clock = [12.0]
    monkeypatch.setattr(api, "monotonic", lambda: clock[0])
    st = build(lab)
    token = quiz(lab, "START")["token"]
    assert quiz(lab, "START", status=409)["code"] == "READER_USED"
    answer(lab, token, who="both", status=409)
    clock[0] += 4.999
    assert answer(lab, token, status=409)["code"] == "TOO_EARLY"
    clock[0] += 0.002
    answer(lab, token, delta=0.0001, status=422)
    assert answer(lab, token)["reading"]["correct"] == 1
    answer(lab, token, status=409)
    for n in range(2, 11):
        token = quiz(lab, "START", n)["token"]
        clock[0] += 5.1
        result = answer(lab, token, n, basis="GROSS" if n == 10 else "NET")
    assert result["reading"] == dict(answered=10, correct=9, gross=1, used=list(range(1, 11)))
    assert result["revision"] == st["revision"] and not result["field_signed"]
    packet = get(lab, path="report")
    assert verify(packet, st["fingerprint"])
    save("simulated-readers.json", packet)
    quiz(lab, "START", 11, status=422)
    assert build(lab)["reading"]["answered"] == 0


def test_A09_reading_cancel_timeout_and_revision(lab, monkeypatch):
    clock = [21.0]
    monkeypatch.setattr(api, "monotonic", lambda: clock[0])
    build(lab)
    t = quiz(lab, "START")["token"]
    assert quiz(lab, "CANCEL", token=t)["reading"]["answered"] == 0
    answer(lab, t, status=409)
    t = quiz(lab, "START")["token"]
    clock[0] += 120
    answer(lab, t, status=409)
    start = quiz(lab, "START")
    assert start["token"] != t
    build(lab, mask="STRICT")
    answer(lab, start["token"], status=409)


def test_A10_grant_expiry_and_stream_interruption(lab):
    import asyncio

    from starlette.requests import Request

    env, _ = lab
    approve(lab)
    old = grant(lab)
    with flow.database(env) as db:
        db.execute("update permit set expires='2020-01-01T00:00:00Z'")
    assert fetch(lab, old).json()["code"] == "GRANT_EXPIRED"
    token = grant(lab)["token"]
    request = Request(
        dict(
            type="http", headers=[(k.lower().encode(), v.encode()) for k, v in env.headers("lead").items()]
        )
    )
    response = api.download(env, request, token)

    async def interrupt():
        assert len(await anext(response.body_iterator)) == 65536
        act(lab, "REVOKE", who="both")
        with pytest.raises(StopAsyncIteration):
            await anext(response.body_iterator)

    asyncio.run(interrupt())
    assert fetch(lab, dict(token=token)).status_code == 404
    last = get(lab)["history"][0]
    assert (
        last["action"] == "DOWNLOAD_END"
        and last["info"]["sent"] == 65536
        and last["info"]["outcome"] == "STOPPED"
    )


def test_A11_concurrent_submit_and_tampered_receiver(lab):
    from concurrent.futures import ThreadPoolExecutor

    env, h = lab
    st = approve(lab)

    def send(_):
        return h.post(
            "/appeal/actions",
            json=dict(case_id=FULL, revision=st["revision"], action="SUBMIT", scenario="LOST_ACK"),
            headers=env.headers("lead", key()),
        ).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(send, range(2))) == [200, 409]
    with flow.database(env) as db:
        assert db.execute("select count(*) from receipt").fetchone()[0] == 1
        db.execute("update receipt set packet='{}'")
    assert act(lab, "RECONCILE", status=409)["code"] == "RECEIPT_INVALID"
    assert get(lab)["status"] == "UNCERTAIN"
    act(lab, "SUBMIT", scenario="NORMAL", status=409)


def test_A12_preview_pin_and_corrupt_artifact(lab):
    env, h = lab
    st = build(lab)

    def preview(name, rev=1):
        return h.get(
            "/appeal/preview",
            params=dict(case_id=FULL, revision=rev, name=name),
            headers=env.headers("lead"),
        )

    for row in st["files"]:
        r = preview(row["name"])
        assert r.status_code == 200 and sha256(r.content).hexdigest() == row["sha256"]
    assert preview("../summary.png").status_code == 404
    assert preview("submission.zip").status_code == 404
    assert preview("ship.png", 0).status_code == 409
    with flow.database(env) as db:
        db.execute("update artifact set payload=? where name='ship.png'", (b"broken",))
    assert preview("ship.png").status_code == 409
    assert act(lab, "REQUEST", status=409)["code"] == "FILE_CHANGED"


def test_A13_history_and_signature_tamper(lab):
    from core.common import Problem

    env, _ = lab
    st = approve(lab)
    report = get(lab, path="report")
    with pytest.raises(Problem):
        verify(report, "9" * 64)
    report["report"]["events"][0]["info"]["reference"] = "changed"
    with pytest.raises(Problem):
        verify(report, st["fingerprint"])
    with flow.database(env) as db:
        db.execute("update event set body='{}' where seq=1")
    assert get(lab, path="report", status=409)["code"] == "APPEAL_CHAIN"


def test_A14_expiry_rejects_grant_and_request(lab, monkeypatch):
    from datetime import timedelta

    from core.common import now

    approve(lab)
    permit = grant(lab)
    monkeypatch.setattr(flow, "now", lambda: now() + timedelta(minutes=16))
    assert fetch(lab, permit).status_code == 409
    assert get(lab)["status"] == "REVOKED"
    act(lab, "SUBMIT", scenario="NORMAL", status=409)


def test_A15_rule_revision_changes_after_approval(lab, monkeypatch):
    approve(lab)
    monkeypatch.setitem(pack.PROFILES["SIM"], "version", "SIM-ALTERED")
    assert get(lab)["status"] == "REVOKED"
    grant(lab, status=409)


def test_A16_confirm_digest_on_checked_version(lab):
    build(lab)
    act(lab, "REQUEST")
    denied = act(lab, "APPROVE", who="both", reviewed_sha256="0" * 64, status=409)
    assert denied["code"] == "REVIEW_REQUIRED"
    assert get(lab)["status"] == "PENDING"
    assert act(lab, "APPROVE", who="both")["status"] == "APPROVED"


def test_A17_retry_cannot_restore_revoked_grant(lab):
    st = approve(lab)
    token = key()
    permit = grant(lab, idem=token)
    assert permit == grant(lab, idem=token)
    act(lab, "REVOKE")
    assert grant(lab, revision=st["revision"], idem=token, status=409)["code"] == "GRANT_REVOKED"
    assert fetch(lab, permit).status_code == 404

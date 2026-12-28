import json

import psycopg
import pytest

from lab.replay import read
from tests.test_evidence_api import history as history
from tests.test_evidence_api import submit as historical
from tests.test_service import key
from tests.test_workflow24 import case, get, post, shipment
from tests.test_workflow24 import warehouse as warehouse


def test_D25_snapshot_and_replay(warehouse):
    env, h = warehouse
    case(warehouse, "one30")
    case(warehouse, "two30")
    snap = get(warehouse, "returns?limit=1")
    b, _ = case(warehouse, "three30")
    other = get(warehouse, "returns?cursor=" + snap["next_cursor"])
    assert all(r["return_id"] != b["return_id"] for r in other["items"])
    path = "events?cursor=" + snap["resume_cursor"]
    events = get(warehouse, path)
    assert any(e["resource_id"] == b["return_id"] for e in events["items"])
    assert get(warehouse, path)["items"] == events["items"]
    assert not get(warehouse, "events?cursor=" + events["resume_cursor"])["items"]
    get(warehouse, path, "reviewerB", 410)
    get(warehouse, "events?cursor=old", code=410)
    with psycopg.connect(env.owner) as c:
        c.execute("update ship_p1.feed_snapshot set expires_at=now()")
    get(warehouse, path, code=410)


def test_D25_late_commit(warehouse):
    env, _ = warehouse
    with psycopg.connect(env.owner) as c:
        c.execute(
            """insert into ship_p1.outbox(tenant_id,event_id,event_type,resource_id,version,scope,request_id)
         values('DEMO',%s,'LATE','Rone30',2,'{"shop_id":"SHOP-A"}',%s)""",
            (key(), key()),
        )
        snap = get(warehouse, "returns")
    x = get(warehouse, "events?cursor=" + snap["resume_cursor"])
    assert any(i["type"] == "LATE" for i in x["items"])


def test_D26_sample20_and_21(history, tmp_path):
    env, h = history
    xs = read("02")["exchanges"]
    for n in [1, 8]:
        assert historical(history, xs[n]["body"]).is_success
    path = "returns/R-01"
    ack = post(history, path + "/receipts", xs[14]["body"], "receiver", 201)
    post(history, path + "/inspections", dict(xs[15]["body"], intake_id=ack["intake_id"]), "receiver", 202)
    st = get(history, path)
    post(history, path + "/reviews", dict(xs[18]["body"], eval_id=st["latest_eval"]["eval_id"]))
    media = get(history, path + "/materials")
    assert len(media["items"]) == 2 and "IN-9016" not in json.dumps(media)
    get(history, path + "/materials", "reviewerB", 404)
    body = xs[19]["body"]
    job = post(history, "exports", body, "lead", 202)
    assert job["status"] == "QUEUED"
    assert env.exports.once()
    url = "exports/" + job["export_id"]
    result = get(history, url, "lead")
    assert result["status"] == "PREVIEW_ONLY" and "MISSING_MEDIA" in result["blocking_reasons"]
    assert not result["zip_sha256"]
    post(
        history,
        url + "/grants",
        dict(export_version=result["version"], purpose="INTERNAL", recipient_ref="team", reason="preview"),
        "lead",
        409,
    )
    req = dict(body, purpose="SUBMISSION", platform="PDD", approval_id=key())
    block = post(history, "exports", req, "lead", 202)
    assert env.exports.once()
    assert get(history, "exports/" + block["export_id"], "lead")["status"] == "BLOCKED"
    preview = h.get("/v1/" + url + "/preview", headers=env.headers("lead"))
    assert preview.content.startswith(b"%PDF")
    assert h.get("/v1/" + url + "/preview", headers=env.headers("reviewerB")).status_code in (403, 404)
    from tests.traces30 import save

    save("preview.pdf", preview.content)
    save("sample.json", dict(summary=media, job=job, result=result))


def complete(line):
    from datetime import timedelta

    from core.common import now, utc

    env, h = line
    eid, _, assets = shipment(line)
    xs = read("02")["exchanges"]
    b: dict = dict(
        xs[7]["body"],
        kind="REFUND_ONLY",
        expected_tracking=[],
        deadline_at=utc(now() + timedelta(days=1)),
        event_id=key(),
    )
    r = post(line, "returns", b, "adapter", 201)
    req = dict(xs[19]["body"], case_version=1, evidence_ids=[eid])
    return r, req, assets


def export(line, req):
    j = post(line, "exports", req, "lead", 202)
    assert line[0].exports.once()
    return get(line, "exports/" + j["export_id"], "lead")


def download(line, job):
    return post(
        line,
        "exports/" + job["export_id"] + "/grants",
        dict(export_version=job["version"], purpose="INTERNAL", recipient_ref="case-team", reason="核对"),
        "lead",
        201,
    )


def pull(line, g, who="lead", span=None):
    env, h = line
    headers = env.headers(who)
    if span is not None:
        headers["Range"] = span
    return h.get("/v1/downloads/" + g["grant_id"], headers=headers)


def test_D27_authority_and_segments(warehouse):
    import io
    import zipfile

    from core.common import Problem
    from tests.traces30 import save
    from worker.bundle import sha, verify

    env, h = warehouse
    r, req, assets = complete(warehouse)
    job = export(warehouse, req)
    assert job["status"] == "READY", job
    grant = download(warehouse, job)
    assert pull(warehouse, grant, "reviewerB").status_code == 404
    q = pull(warehouse, grant)
    assert q.status_code == 200 and sha(q.content) == job["zip_sha256"]
    public = env.exports.key.public_key()
    m = verify(q.content, public)
    broken = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(q.content)) as z, zipfile.ZipFile(broken, "w") as target:
        assert all(b"OUT-0081" not in z.read(n) for n in z.namelist())
        first = next(n for n in z.namelist() if n.endswith(".png"))
        for n in z.namelist():
            target.writestr(n, z.read(n) + (b"x" if n == first else b""))
    with pytest.raises(Problem, match="CHANGED_FILE:" + first):
        verify(broken.getvalue(), public)
    save("internal.zip", q.content)
    save("export-public-key.hex", public.public_bytes_raw().hex().encode())
    save("manifest.json", m)
    for span, expected in [
        ("bytes=10-93", q.content[10:94]),
        ("bytes=-50", q.content[-50:]),
        ("bytes=51-", q.content[51:]),
    ]:
        res = pull(warehouse, grant, span=span)
        assert res.status_code == 206 and res.content == expected
    for span in ["bytes=1-3,6-8", "bytes=99999999-", "bytes=10-8", "bytes=-0"]:
        assert pull(warehouse, grant, span=span).status_code == 416
    expired = download(warehouse, job)
    with psycopg.connect(env.owner) as c:
        c.execute(
            "update ship_p1.access_grant set expires_at=now() where grant_id=%s", (expired["grant_id"],)
        )
    assert pull(warehouse, expired).status_code == 404
    v = dict(
        case_version=1,
        evidence_id=req["evidence_ids"][0],
        asset_id=assets[0]["asset_id"],
        asset_version=assets[0]["version_id"],
        purpose="REVIEW",
    )
    g = post(warehouse, "returns/R-01/view-grants", v, "reviewer", 201)
    post(warehouse, "returns/R-01/view-grants", dict(v, asset_version=key()), "reviewer", 409)
    assert pull(warehouse, g, "lead").status_code == 404
    original = pull(warehouse, g, "reviewer")
    assert original.status_code == 200 and sha(original.content) == assets[0]["sha256"]
    import asyncio

    from fastapi import Request

    from core.uow import Context
    from gateway.stream import respond

    response = respond(
        env.app.state.db,
        env.deps,
        Context("DEMO", "lead", key()),
        Request({"type": "http", "headers": []}),
        grant["grant_id"],
        False,
    )

    async def revoke_in_flight():
        part = await anext(response.body_iterator)
        assert part == q.content[:65536] and len(q.content) > len(part)
        post(
            warehouse,
            "exports/" + job["export_id"] + "/revocations",
            dict(export_version=job["version"], reason="撤回"),
            "lead",
        )
        with pytest.raises(StopAsyncIteration):
            await anext(response.body_iterator)

    asyncio.run(revoke_in_flight())
    with env.app.state.db.transaction("DEMO") as c:
        assert (
            c.execute(
                "select count(*) n from access_segment join read_lease using(tenant_id,lease_id) where bytes_sent=65536 and outcome='STOPPED' and closed_at is not null"
            ).fetchone()["n"]
            == 1
        )
    assert pull(warehouse, grant, span="bytes=10-").status_code == 404
    with env.app.state.db.transaction("DEMO") as c:
        save(
            "segments.json",
            c.execute("select first_byte,last_byte,bytes_sent,outcome from access_segment").fetchall(),
        )
    job = export(warehouse, req)
    g = download(warehouse, job)
    from tests.test_service import order, push

    target = order("after27")
    assert push(h, env, target).is_success
    link = dict(
        evidence_version=2,
        from_mapping_version=1,
        to_order_id=target["order_id"],
        to_package_id=target["packages"][0]["package_id"],
        to_return_id=None,
        reason="复核原箱",
    )
    t = post(warehouse, "evidence/" + v["evidence_id"] + "/binding-requests", link, "lead", 201)
    post(
        warehouse,
        "binding-requests/" + t["binding_request_id"] + "/resolution",
        dict(request_version=1, expected_evidence_version=2, action="ACCEPT", reason="核对"),
        "both",
    )
    assert pull(warehouse, g, span="bytes=3-").status_code == 404
    assert get(warehouse, "exports/" + job["export_id"], "lead")["status"] == "REVOKED"


def test_D26_reject_extra_files():
    import io
    import zipfile

    from core.common import Problem
    from worker.bundle import verify

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("../unsafe", b"extra")
    with pytest.raises(Problem, match="UNEXPECTED_PATH"):
        verify(buf.getvalue(), None)


def test_D26_multiple_shipments_not_comparable():
    from templates.appeal import single

    one = dict(purpose="SHIPMENT", net=1750)
    two = dict(purpose="SHIPMENT", net=2300)
    ret = dict(purpose="RETURN", net=1500)
    assert single([one, ret], "SHIPMENT") == one
    assert single([one, two, ret], "SHIPMENT") is None
    assert single([two, one, ret], "SHIPMENT") is None
    assert single([one, two, ret], "RETURN") == ret

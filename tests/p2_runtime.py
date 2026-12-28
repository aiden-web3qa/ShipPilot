import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import psycopg
import pytest

from lab.cluster import temporary
from lab.replay import read
from lab.runtime import laboratory
from lab.server import serve
from tests.test_delivery30 import complete, download, export, pull
from tests.test_service import key
from tests.test_workflow24 import case, get, post


def save(name, value):
    if folder := os.getenv("P2_REPORT"):
        target = Path(folder)
        target.mkdir(exist_ok=True, parents=True)
        (target / (name + ".json")).write_text(
            json.dumps(value, ensure_ascii=False, indent=2, default=str), "utf8"
        )


@pytest.fixture(scope="module")
def line(tmp_path_factory):
    with (
        temporary() as pg,
        laboratory(pg, tmp_path_factory.mktemp("assist"), phase2=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, timeout=30, trust_env=False) as client,
    ):
        yield env, client


def call(line, rid, suffix="", body=None, status=200, who="lead", idem=None):
    env, h = line
    url = "/v2/returns/" + rid + "/assist" + suffix
    resp = (
        h.get(url, headers=env.headers(who))
        if body is None
        else h.post(url, json=body, headers=env.headers(who, idem or key()))
    )
    assert resp.status_code == status, (status, resp.status_code, resp.text[:300])
    return resp.json()


def submit(line, rid, v=0, **kw):
    return call(line, rid, "/photos", dict(case_version=1, previous=v, kind="OCR", demo="match") | kw, 202)


def test_T12_02_timeout_manual(line):
    env, h = line
    b, _ = case(line, "late")
    rid = b["return_id"]
    item = submit(line, rid)
    assert item["status"] == "PENDING"
    time.sleep(5.06)
    state = call(line, rid)["OCR"]
    assert state["status"] == "AI_TIMEOUT" and state["result"] is None
    value = dict(
        task_id=item["task_id"],
        revision=state["revision"],
        tracking="001",
        seal="F-29",
        reason="现场手工核对",
    )
    human = call(line, rid, "/confirm", value)
    assert human["manual"]["tracking"] == "001"
    env.assist.process(item["task_id"])
    env.assist.process(item["task_id"])
    result = call(line, rid)["OCR"]
    assert result["result"] is None and result["manual"] == human["manual"]
    assert result["status"] == "AI_TIMEOUT" and result["attempts"] == 1
    save("timeout", result)


def test_T12_03_retake(line):
    env, h = line
    b, _ = case(line, "newphoto")
    rid = b["return_id"]
    old = submit(line, rid)
    latest = submit(line, rid, 1, demo="uncertain")
    env.assist.process(old["task_id"])
    assert call(line, rid)["OCR"]["task_id"] == latest["task_id"]
    env.assist.process(latest["task_id"])
    current = call(line, rid)
    assert current["OCR"]["status"] == "READY" and current["OCR"]["result"]["tracking"]["matched"] is None
    assert current["history"][-1]["status"] == "SUPERSEDED"
    call(line, rid, who="reviewerB", status=404)
    save("retake", dict(old=current["history"], visible=current["OCR"]["input_version"]))


def test_T12_04_lock(line):
    from datetime import UTC, datetime

    from phase2.jobs import decide

    t = datetime.now(UTC)
    assert decide(t, t, True, False) == "AI_TIMEOUT"
    env, h = line
    b, _ = case(line, "dbwait")
    rid = b["return_id"]
    item = submit(line, rid)
    tid = item["task_id"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        with psycopg.connect(env.owner) as c:
            c.execute("select * from ship_p1.p2_task where task_id=%s for update", (tid,))
            c.execute(
                "select pg_sleep(greatest(0,extract(epoch from deadline_at-clock_timestamp())-0.20)) from ship_p1.p2_task where task_id=%s",
                (tid,),
            )
            future = pool.submit(env.assist.finish, tid, {"value": "late"}, None)
            time.sleep(0.53)
        future.result()
    result = call(line, rid)["OCR"]
    assert result["status"] == "AI_TIMEOUT" and result["result"] is None
    save("lock", result)


def test_T12_05_delivery_repeated(line):
    env, h = line
    rid = case(line, "delivery2")[0]["return_id"]
    idem = key()
    body = dict(case_version=1, previous=0, kind="OCR", demo="match")
    job = call(line, rid, "/photos", body, 202, idem=idem)
    assert call(line, rid, "/photos", body, 202, idem=idem)["task_id"] == job["task_id"]
    call(line, rid, "/photos", dict(body, demo="blur"), 409, idem=idem)
    tid = job["task_id"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(env.assist.process, [tid, tid]))
    state = call(line, rid)
    assert state["OCR"]["attempts"] == 1 and state["OCR"]["status"] == "READY"
    assert state["seq"] == 2
    assert call(line, rid, "/events?after=1")["events"][0]["seq"] == 2
    call(line, rid, "/events?after=999", status=410)
    save("duplicate", dict(attempts=1, events=state["seq"], status="READY"))


def test_T12_01_inputs(line):
    env, h = line
    rid = case(line, "inputs")[0]["return_id"]
    import base64

    body = dict(case_version=1, previous=0, kind="OCR", image="not an image")
    call(line, rid, "/photos", body, 422)
    body["image"] = base64.b64encode(b"not a jpeg").decode()
    call(line, rid, "/photos", body, 422)
    assert not call(line, rid)["OCR"]
    first = submit(line, rid)
    env.assist.process(first["task_id"])
    s = call(line, rid)["OCR"]
    assert s["status"] == "READY" and s["result"]["seal"]["matched"] is None
    assert h.get(s["picture"], headers=env.headers("reviewerB")).status_code == 404
    assert h.get(s["picture"], headers=env.headers("reviewer")).headers["content-type"] == "image/jpeg"
    call(line, rid, "/photos", dict(case_version=1, previous=0, kind="OCR", demo="blur"), 409)


def test_T18_02_manual_when_disabled(line):
    env, h = line
    post(line, "orders/events", read("02")["exchanges"][0]["body"], "adapter")
    r, req, _ = complete(line)
    job = export(line, req)
    g = download(line, job)
    env.assist.enabled = False
    try:
        rid = case(line, "fallback")[0]["return_id"]
        s = submit(line, rid)
        assert s["status"] == "MANUAL" and s["deadline_at"] is None
        call(line, rid, "/graph", status=503)
        assert pull(line, g).is_success
        prev = get(line, "returns/" + rid)
        body = dict(
            action="REQUEST_INFO",
            case_version=1,
            reason="手工核实",
            eval_id=prev["latest_eval"]["eval_id"],
            evidence_ids=[],
        )
        idem = key()
        result = post(line, "returns/" + rid + "/reviews", body, idem=idem)
        assert post(line, "returns/" + rid + "/reviews", body, idem=idem) == result
        assert get(line, "returns/" + rid)["version"] == 2
        save("fallback", dict(graph=503, task="MANUAL", deadline=None, first_phase_review=2, zip_read=True))
    finally:
        env.assist.enabled = True


def test_T12_05_contract_and_roles(line):
    from jsonschema import Draft202012Validator, FormatChecker
    from openapi_spec_validator import validate

    spec = json.loads(Path("contracts/assist.json").read_text("utf8"))
    validate(spec)
    schemas = spec["components"]["schemas"]

    def check(kind, value):
        rule = Draft202012Validator(
            {"components": spec["components"], "$ref": "#/components/schemas/" + kind},
            format_checker=FormatChecker(),
        )
        rule.validate(value)
        return value

    env, h = line
    rid = case(line, "-contract")[0]["return_id"]
    check("Snapshot", call(line, rid))
    for kind, scene in [("OCR", "match"), ("COMPARE", "product")]:
        b = check("Photo", dict(case_version=1, previous=0, kind=kind, demo=scene))
        t = check("Task", call(line, rid, "/photos", b, 202))
        env.assist.process(t["task_id"])
        final = check("Snapshot", call(line, rid))[kind]
        assert final["status"] == "READY"
        check("Task", final)
        check("Record", check("Snapshot", call(line, rid, who="receiver"))[kind])
        original = h.get(t["picture"], headers=env.headers("lead"))
        assert original.status_code == 200 and original.content.startswith(b"\xff\xd8")
        if kind == "OCR":
            manual = check(
                "Confirm",
                dict(
                    task_id=t["task_id"],
                    revision=final["revision"],
                    tracking="IN-9016",
                    seal="F-28",
                    reason="核对打印原文",
                ),
            )
            check("Task", call(line, rid, "/confirm", manual))
        else:
            withdraw = check("Withdraw", dict(sample_id="B2", reason="模拟撤回"))
            check("Withdrawn", call(line, rid, "/withdraw", withdraw))
        check("History", call(line, rid, "/history/" + t["task_id"]))
    check("Snapshot", call(line, rid))
    check("Events", call(line, rid, "/events?after=0"))
    check("Problem", call(line, rid, "/events?after=998", status=410))
    graph = check("Graph", call(line, rid, "/graph"))
    node = next(n["id"] for n in graph["nodes"] if n["kind"] == "phone")
    change = check("Correction", dict(node_id=node, action="WRONG", reason="模拟号码更正"))
    check("Graph", call(line, rid, "/graph", change))
    assert len(spec["paths"]) == 8 and len(schemas) == 16
    save(
        "contract",
        dict(
            operations=9, schemas=len(schemas), version=spec["openapi"], positive=True, expired_cursor=410
        ),
    )

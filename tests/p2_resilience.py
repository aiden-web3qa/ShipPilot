"""Cross-check the second phase API with first-phase state and persisted delivery records."""

import base64
import hashlib
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import psycopg
import pytest

from phase2 import jobs, ocr
from tests.p2_runtime import call, submit
from tests.p2_runtime import line as line
from tests.test_service import key
from tests.test_workflow24 import case, get, post


def confirm(job):
    return dict(
        task_id=job["task_id"],
        revision=job["revision"],
        tracking="000167",
        seal="F-09",
        reason="已目视核验原图",
    )


def test_T12_05_redrive_after_send_without_ack(line):
    env, _ = line
    rid = case(line, "ackloss")[0]["return_id"]
    job = submit(line, rid)
    tid = job["task_id"]
    bus = []

    def crash(item):
        bus.append(item)
        raise ConnectionError("sent without acknowledgement")

    with pytest.raises(ConnectionError):
        env.assist.dispatch("OCR", crash)
    env.assist.dispatch("OCR", bus.append)
    assert bus.count(tid) == 2
    for item in bus:
        env.assist.process(item)
    snapshot = call(line, rid)
    assert snapshot["OCR"]["status"] == "READY"
    assert snapshot["OCR"]["attempts"] == 1
    assert tid not in env.assist.due("OCR")
    replay = call(line, rid, "/events?after=0")
    assert replay["seq"] == snapshot["seq"] == 2
    assert [e["revision"] for e in replay["events"]] == [1, 2]


def test_T12_02_manual_while_processing(line, monkeypatch):
    env, _ = line
    rid = case(line, "managed")[0]["return_id"]
    evaluation = get(line, "returns/" + rid)["latest_eval"]
    job = submit(line, rid)
    started, resume = Event(), Event()
    actual = ocr.recognize

    def hold(*args, **kwargs):
        started.set()
        assert resume.wait(15)
        return actual(*args, **kwargs)

    monkeypatch.setattr(ocr, "recognize", hold)
    body, idem = confirm(job), key()
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(env.assist.process, job["task_id"])
        try:
            assert started.wait(10)
            manual = call(line, rid, "/confirm", body, idem=idem)
            assert manual["status"] == "MANUAL" and manual["reason"] == "MANUAL_FIRST"
            assert manual["manual"]["tracking"] == "000167"
        finally:
            resume.set()
        worker.result()
    assert call(line, rid, "/confirm", body, idem=idem)["manual"] == manual["manual"]
    call(line, rid, "/confirm", dict(body, tracking="123"), 409, idem=idem)
    call(line, rid, "/confirm", dict(body, revision=manual["revision"]), 409)
    summary = call(line, rid)
    assert summary["seq"] == 2
    assert summary["OCR"]["result"] is None and summary["OCR"]["manual"] == manual["manual"]
    history = "/history/" + job["task_id"]
    call(line, rid, history, who="reviewer", status=403)
    late = call(line, rid, history)["analysis"]
    assert late["outcome"] == "LATE_OR_OBSOLETE" and late["payload"]["tracking"]
    assert get(line, "returns/" + rid)["latest_eval"] == evaluation


def test_T12_03_new_case_version_obsoletes_old_task(line):
    env, _ = line
    ret, state = case(line, "manualversion")
    rid = ret["return_id"]
    path = "returns/" + rid
    previous = submit(line, rid)
    update = dict(
        action="REQUEST_INFO",
        eval_id=state["latest_eval"]["eval_id"],
        evidence_ids=[],
        reason="复核补充信息",
        case_version=1,
    )
    changed = post(line, path + "/reviews", update)
    assert changed["version"] == 2
    env.assist.process(previous["task_id"])
    summary = call(line, rid)
    assert summary["case_version"] == 2 and summary["OCR"] is None
    assert summary["history"][0]["status"] == "SUPERSEDED"
    call(line, rid, "/confirm", confirm(previous), 409)
    assert line[1].get(previous["picture"], headers=env.headers("lead")).status_code == 409
    stale = dict(case_version=1, previous=1, kind="OCR", demo="match")
    call(line, rid, "/photos", stale, 409)
    current = submit(line, rid, 1, case_version=2)
    assert current["input_version"] == 2 and current["source"]["tracking_version"] == 2
    env.assist.process(current["task_id"])
    assert get(line, path)["version"] == 2


def test_T12_01_same_shop_sibling_case_and_roles(line):
    env, client = line
    rid = case(line, "sibling1")[0]["return_id"]
    other = case(line, "sibling2")[0]["return_id"]
    item = submit(line, rid)
    call(line, other, "/confirm", confirm(item), 404)
    call(line, other, "/history/" + item["task_id"], status=404)
    wrong = item["picture"].replace(rid, other)
    assert client.get(wrong, headers=env.headers("lead")).status_code == 404
    call(line, rid, "/confirm", confirm(item), 403, who="receiver")
    call(line, rid, status=404, who="otherTenant")
    call(line, rid, status=403, who="picker")
    assert call(line, other)["seq"] == 0
    assert call(line, rid)["OCR"]["manual"] is None
    env.assist.process(item["task_id"])
    assert client.get(item["picture"], headers=env.headers("receiver")).status_code == 403
    only = call(line, rid, who="receiver")["OCR"]
    assert {"manual", "result", "source", "picture"}.isdisjoint(only)
    request = dict(case_version=1, previous=0, kind="COMPARE", demo="product")
    idem = key()
    job = call(line, rid, "/photos", request, 202, "receiver", idem)
    assert {"manual", "result", "source", "picture"}.isdisjoint(job)
    env.assist.process(job["task_id"])
    again = call(line, rid, "/photos", request, 202, "receiver", idem)
    assert again["status"] == "READY" and "result" not in again
    assert {"tracking", "tracking_version", "seal", "seal_source"}.isdisjoint(
        call(line, rid)["COMPARE"]["source"]
    )


def test_T12_01_reject_boolean_as_revision(line):
    env, _ = line
    rid = case(line, "revisiontype")[0]["return_id"]
    item = submit(line, rid)
    try:
        call(line, rid, "/confirm", dict(confirm(item), revision=True), 422)
        assert call(line, rid)["OCR"]["manual"] is None
    finally:
        env.assist.process(item["task_id"])


def test_T12_01_jpeg_incomplete_or_damaged_after_acceptance(line):
    env, h = line
    rid = case(line, "damaged")[0]["return_id"]
    raw = ocr.demo_photo("match")
    document = dict(kind="OCR", previous=0, case_version=1)
    for invalid in (raw[: len(raw) // 2], raw + bytes(4194304 - len(raw) + 1)):
        call(line, rid, "/photos", dict(document, image=base64.b64encode(invalid).decode()), 422)
    assert call(line, rid)["seq"] == 0
    item = call(line, rid, "/photos", dict(document, image=base64.b64encode(raw).decode()), 202)
    assert item["source_hash"] == hashlib.sha256(raw).hexdigest()
    assert h.get(item["picture"], headers=env.headers("reviewer")).content == raw
    with psycopg.connect(env.owner) as c:
        c.execute(
            "update ship_p1.p2_task set source_image=%s where task_id=%s",
            (raw[:-100], item["task_id"]),
        )
    env.assist.process(item["task_id"])
    failed = call(line, rid)["OCR"]
    assert failed["status"] == "FAILED" and failed["result"] is None
    assert h.get(item["picture"], headers=env.headers("lead")).status_code == 503
    repaired = submit(line, rid, 1)
    env.assist.process(repaired["task_id"])
    assert call(line, rid)["OCR"]["status"] == "READY"


def test_T12_02_overload_does_not_block_comparison(line, monkeypatch):
    env, _ = line
    rid = case(line, "overload")[0]["return_id"]
    monkeypatch.setitem(env.assist.limit, "OCR", 0)
    blocked = submit(line, rid)
    assert blocked["status"] == "AI_TIMEOUT" and blocked["reason"] == "OVERLOAD"
    assert blocked["task_id"] not in env.assist.due("OCR")
    assert call(line, rid, "/confirm", confirm(blocked))["manual"]["seal"] == "F-09"
    compare = submit(line, rid, kind="COMPARE", demo="product")
    assert compare["task_id"] in env.assist.due("COMPARE")
    env.assist.process(compare["task_id"])
    state = call(line, rid)
    assert state["COMPARE"]["status"] == "READY"
    assert state["OCR"]["attempts"] == 0


def test_T12_02_parallel_cases_honor_lane_limit(line, monkeypatch):
    env, _ = line
    first, second = [case(line, s)[0]["return_id"] for s in ("quotaA", "quotaB")]
    monkeypatch.setitem(env.assist.limit, "OCR", 1)
    waiting, release, entered = Event(), Event(), Event()
    emit, create = jobs.event, jobs.create

    def hold(c, x, t, action):
        if action == "PHOTO" and t["return_id"] == first:
            waiting.set()
            assert release.wait(10)
        return emit(c, x, t, action)

    def observe(c, x, r, *args, **kwargs):
        if r["return_id"] == second:
            entered.set()
        return create(c, x, r, *args, **kwargs)

    monkeypatch.setattr(jobs, "event", hold)
    monkeypatch.setattr(jobs, "create", observe)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(submit, line, first)
        try:
            assert waiting.wait(5)
            b = pool.submit(submit, line, second)
            assert entered.wait(5)
            release.wait(0.3)
        finally:
            release.set()
        results = a.result(), b.result()
    for item in results:
        if item["status"] == "PENDING":
            env.assist.process(item["task_id"])
    assert results[0]["status"] == "PENDING"
    assert results[1]["reason"] == "OVERLOAD" and results[1]["status"] == "AI_TIMEOUT"


def test_T12_02_paused_queue_expires_without_browser_read(line, monkeypatch):
    from time import monotonic, sleep

    from phase2.runtime import running

    env, _ = line
    rid = case(line, "watchdog")[0]["return_id"]
    monkeypatch.delenv("P2_REDIS_URL", raising=False)
    monkeypatch.setattr(env.assist, "paused", True)
    with running(env):
        item = submit(line, rid)
        assert item["status"] == "PENDING"
        with psycopg.connect(env.owner, autocommit=True) as c:
            stop = monotonic() + 10
            while True:
                expiry_row = c.execute(
                    """select status,reason,decided_at>=deadline_at,send_count
                    from ship_p1.p2_task join ship_p1.p2_delivery using (tenant_id,task_id)
                    where task_id=%s""",
                    (item["task_id"],),
                ).fetchone()
                assert expiry_row is not None
                status, reason, ontime, attempts = expiry_row
                if status != "PENDING" or monotonic() > stop:
                    break
                sleep(0.1)
            assert (status, reason, ontime, attempts) == ("AI_TIMEOUT", "DEADLINE", True, 0)
        assert call(line, rid)["seq"] == 2


def test_T14_01_graph_authorization_and_replay(line):
    rid = case(line, "graphreplay")[0]["return_id"]
    prior = get(line, "returns/" + rid)["latest_eval"]
    call(line, rid, "/graph", who="receiver", status=403)
    call(line, rid, "/graph", who="reviewerB", status=404)
    graph = call(line, rid, "/graph", who="reviewer")
    node = next(n for n in graph["nodes"] if n["kind"] == "phone")
    feedback = dict(node_id=node["id"], action="WRONG", reason="人工核实号码有误")
    call(line, rid, "/graph", feedback, 403, who="reviewer")
    idem = key()
    corrected = call(line, rid, "/graph", feedback, idem=idem)
    assert corrected["generation"] == graph["generation"] + 1
    assert not any(n["kind"] == "phone" for n in corrected["nodes"])
    assert feedback["reason"] not in str(corrected)
    assert call(line, rid, "/graph", feedback, idem=idem)["generation"] == corrected["generation"]
    call(line, rid, "/graph", feedback, 409)
    call(line, rid, "/graph", dict(feedback, action="PUBLIC"), 409, idem=idem)
    assert get(line, "returns/" + rid)["latest_eval"] == prior


def test_T13_04_sample_removed_from_sibling_case_and_history(line):
    env, _ = line
    photos = []
    for label in ("retref1", "retref2"):
        rid = case(line, label)[0]["return_id"]
        item = submit(line, rid, kind="COMPARE", demo="product")
        env.assist.process(item["task_id"])
        current = call(line, rid)["COMPARE"]
        assert current["status"] == "READY" and current["result"]["batch"]["score"] is not None
        photos.append((rid, item))
    case_id, _ = photos[0]
    feedback = dict(sample_id="B1", reason="现场发现标签错贴")
    call(line, case_id, "/withdraw", feedback, 403, who="reviewer")
    call(line, case_id, "/withdraw", feedback, 404, who="otherTenant")
    idem = key()
    assert call(line, case_id, "/withdraw", feedback, idem=idem)["withdrawn"]
    assert call(line, case_id, "/withdraw", feedback, idem=idem)["withdrawn"]
    for rid, item in photos:
        snap = call(line, rid)
        assert snap["invalidations"] == 1
        current = snap["COMPARE"]["result"]
        history = call(line, rid, "/history/" + item["task_id"])["analysis"]["payload"]
        for reference in (current, history):
            assert reference["withdrawn"]
            assert reference["batch"]["score"] is None and not reference["batch"]["samples"]
            assert not any(row["kind"] == "batch" for row in reference["images"])
            assert reference["shipment"]["score"] is not None

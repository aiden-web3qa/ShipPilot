"""T18. Real loopback HTTP and disposable PostgreSQL. No external services."""

import json
import os
import time
from datetime import timedelta
from pathlib import Path
from threading import enumerate as threads

import httpx
import pytest

from core.audit import audit_rows, validate_chain
from core.common import now, utc
from edge import intake
from edge.runtime import transaction
from lab.cluster import temporary
from lab.replay import read
from lab.runtime import laboratory
from lab.server import serve
from phase3 import shadow
from phase3.runtime import running
from tests.p2_runtime import call as assist
from tests.p2_runtime import submit as photo
from tests.p3_shadow import api as evaluator
from tests.p3_timeproof import call as stamp
from tests.test_delivery30 import complete, download, export, pull
from tests.test_pipeline import make_session, submit
from tests.test_service import key
from tests.test_station import command, packet, send, wait
from tests.test_workflow24 import case, get, post
from worker.anchor import anchor_once
from worker.bundle import sha, verify


@pytest.fixture(scope="module")
def record():
    results: dict = {}
    yield results
    if folder := os.getenv("P3_REPORT"):
        path = Path(folder)
        path.mkdir(exist_ok=True, parents=True)
        (path / "runtime.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), "utf8")


@pytest.fixture
def line(tmp_path, monkeypatch):
    # Never consume jobs from a configured broker during an isolated outage rehearsal.
    monkeypatch.delenv("P2_REDIS_URL", raising=False)
    with (
        temporary() as pg,
        laboratory(pg, tmp_path, phase3=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, timeout=40, trust_env=False) as h,
    ):
        post((env, h), "orders/events", read("02")["exchanges"][0]["body"], "adapter")
        yield env, h


def offline_dispatch(line):
    env, h = line
    b = dict(packet(h, env), scan_value="OUT-0081", local_ticket_id="OFF-01")
    env.supervisor.offline.add("ST-03")
    try:
        with pytest.MonkeyPatch.context() as mp:
            original = h.send

            def local_only(req, **opts):
                assert req.url.path.startswith("/edge/v1/") or req.url.path == "/lab/device", req.url.path
                return original(req, **opts)

            mp.setattr(h, "send", local_only)
            response = send(h, env, b)
            assert response.status_code == 202, response.text
            sid = response.json()["session_id"]
            wait(h, env, sid)
            state = h.get("/lab/device?station=ST-03", headers={"X-Lab-Key": env.session}).json()
            assert state["offline"] and not (state.get("matched") or {}).get("candidates")
            tare = dict(packaging_g=180, ice_g=300, other_tare_g=0)
            env.supervisor.replay(sid, "standard", measurements=tare)
            command(h, env, sid, "SET_TARE", **tare, tare_record_id=key()).raise_for_status()
            time.sleep(0.25)
            command(h, env, sid, "SEAL", weight_version=2, seal_ref="S-012").raise_for_status()
            wait(h, env, sid, "SEALED")
            with transaction(env.edge) as c:
                saved = c.execute(
                    """select s.evidence_id, j.state, s.sha256, s.body from sealed_manifest s
                        join transfer j using(tenant,evidence_id)
                        join local_session l using(tenant,evidence_id) where l.session_id=?""",
                    (sid,),
                ).fetchone()
                assert saved["state"] == "HASHED" and json.loads(saved["body"])["scan_value"] == "OUT-0081"
                eid = saved["evidence_id"]
    finally:
        env.supervisor.offline.discard("ST-03")
    initial = submit(env, h, eid)
    assert initial["manifest_sha256"] == saved["sha256"] and initial["binding"] == "UNBOUND"
    assert initial["integrity"] == "VERIFIED" and initial["time_proof"] == "SERVER_SIGNED"
    task = post(
        line,
        "evidence/" + eid + "/binding-requests",
        dict(
            evidence_version=initial["version"],
            from_mapping_version=None,
            to_order_id="O-2601",
            to_package_id="P-01",
            to_return_id=None,
            reason="复网后核对运单及发货称量记录",
        ),
        "lead",
        201,
    )
    body = dict(
        request_version=1,
        expected_evidence_version=initial["version"],
        action="ACCEPT",
        reason="复核单号一致",
    )
    answer = post(line, "binding-requests/" + task["binding_request_id"] + "/resolution", body, "both")
    assert answer["mapping_version"] == 1
    linked = get(line, "evidence/" + eid)
    assert linked["receipt"] == initial["receipt"] and linked["binding"] == "BOUND"
    return linked


def review_once(line, rid, action, eids):
    env, _ = line
    path = "returns/" + rid
    before = get(line, path)
    evaluation = before["latest_eval"]["eval_id"]
    body = dict(
        case_version=before["version"],
        action=action,
        reason="人工核对运输封签和实物",
        eval_id=evaluation,
        evidence_ids=eids,
    )
    idem = key()
    result = post(line, path + "/reviews", body, idem=idem)
    assert post(line, path + "/reviews", body, idem=idem) == result
    assert get(line, path)["version"] == before["version"] + 1 == result["version"]
    with env.app.state.db.transaction("DEMO") as c:
        assert (
            c.execute(
                "select count(*) n from case_action where return_id=%s and action=%s and eval_id=%s",
                (rid, action, evaluation),
            ).fetchone()["n"]
            == 1
        )
        assert (
            c.execute(
                "select count(*) n from outbox where resource_id=%s and event_type=%s",
                (rid, "REVIEW_" + action),
            ).fetchone()["n"]
            == 1
        )
    return result


def intake_return(line, rid):
    env, h = line
    xs = read("02")["exchanges"]
    ret = make_session(env, h, "RC-02", label="BOX-RET", unpack=True)
    incoming = submit(env, h, ret)
    assert incoming["integrity"] == "VERIFIED" and incoming["return_id"] == rid
    # Replay the actual station outbox. Its recorded slot and hand-off must follow the parcel.
    details = dict(
        xs[15]["body"],
        evidence_id=ret,
        weight_version=2,
        asset_ids=[a["asset_id"] for a in incoming["receipt"]["body"]["objects"]],
        condition_notes=["人工核对外箱及拆包画面"],
    )
    details.pop("intake_id")
    details.pop("case_version")
    receipt = dict(case_version=1, evidence_id=ret, mapping_version=incoming["mapping_version"])
    intake.enqueue(env.edge, "BOX-RET", rid, receipt, details)
    seen = []

    def deliver(path, body, idem):
        seen.append(path)
        return post(line, path, body, "receiver", 202 if path.endswith("/inspections") else 201, idem)

    inspected = intake.flush(env.edge, "BOX-RET", deliver)
    assert intake.flush(env.edge, "BOX-RET", deliver) == inspected
    assert seen == ["custody", "returns/" + rid + "/receipts", "returns/" + rid + "/inspections"]
    assert inspected["status"] == "MANUAL" and inspected["model_version"] is None
    return incoming


def test_T18_01_offline_to_signed_internal_export(line, record):
    env, _ = line
    env.assist.enabled = False
    xs = read("02")["exchanges"]
    out = offline_dispatch(line)
    body = dict(xs[7]["body"], deadline_at=utc(now() + timedelta(days=1)))
    rid = post(line, "returns", body, "adapter", 201)["return_id"]
    incoming = intake_return(line, rid)
    ret = incoming["evidence_id"]
    eids = [out["evidence_id"], ret]
    result = review_once(line, rid, "ESCALATE", eids)
    job = export(line, dict(xs[19]["body"], evidence_ids=eids, case_version=result["version"]))
    assert job["status"] == "READY", job
    data = pull(line, download(line, job))
    assert data.is_success and sha(data.content) == job["zip_sha256"]
    manifest = verify(data.content, env.exports.key.public_key())
    anchor = anchor_once(env.dsns["anchor"], "DEMO", env.vault, env.anchor_sign)
    logs = audit_rows(env.dsns["inspector"], "DEMO")
    assert validate_chain(logs, anchor, env.anchor_sign.public_key(), "DEMO")["anchored"] == len(logs)
    assert {*eids, rid, job["export_id"]} <= {a["resource_id"] for a in logs}
    record["T18-01"] = dict(
        offline="HASHED",
        custody_replay=True,
        reconnect="UNBOUND",
        dual_review="BOUND",
        objects=[len(item["receipt"]["body"]["objects"]) for item in (out, incoming)],
        receipts=[item["receipt"]["body"]["receipt_id"] for item in (out, incoming)],
        review=result["status"],
        eval_id=result["latest_eval"]["eval_id"],
        anchored_events=len(logs),
        export="INTERNAL",
        verified_files=len(manifest["files"]),
        zip_sha256=job["zip_sha256"],
    )


def eventually(observe, accept=bool, timeout=25):
    end = time.monotonic() + timeout
    while True:
        value = observe()
        if accept(value):
            return value
        assert time.monotonic() < end, value
        time.sleep(0.15)


def dependencies_down(*args, **kwargs):
    raise TimeoutError("simulated outage")


def assert_stopped():
    assert not [t.name for t in threads() if t.name in {"timeproof", "shadow-evaluation"}]


def test_T18_02_queue_graph_model_tsa_outage(line, record, monkeypatch):
    env, _ = line
    _, req, _ = complete(line)
    eid = req["evidence_ids"][0]
    job = export(line, req)
    grant = download(line, job)
    original = pull(line, grant).content
    assert sha(original) == job["zip_sha256"]
    rid = case(line, "-9016")[0]["return_id"]
    accepted = intake_return(line, rid)
    before = get(line, "returns/" + rid)
    # Submit before an outage. Leave the original receipt and first-phase workers live.
    pending = stamp(line, "submit", eid)
    assert pending["state"] == "QUEUED"
    with monkeypatch.context() as mp:
        mp.setattr(env.assist, "paused", True)
        mp.setattr(env.assist, "enabled", False)
        mp.setattr(shadow.model, "predict", dependencies_down)
        mp.setattr(env.timeproof.tsa, "issue", dependencies_down)
        with running(env):
            eventually(lambda: env.shadow_errors > 0)
            failed = eventually(lambda: stamp(line, eid=eid), lambda s: s["state"] == "TSA_PENDING")
            assert failed["proof"] is None and failed["source"] == pending["source"]
            assert not evaluator(line)["pairs"]
            assert before["active_receipts"] and before["inspection_ids"]
            manual = photo(line, rid, case_version=before["version"])
            assert manual["status"] == "MANUAL" and manual["deadline_at"] is None
            assist(line, rid, "/graph", status=503)
            observed = dict(
                task_id=manual["task_id"],
                revision=manual["revision"],
                tracking="IN-9016",
                seal="F-28",
                reason="人工核查入库照片",
            )
            confirmed = assist(line, rid, "/confirm", observed)
            assert confirmed["manual"]["tracking"] == observed["tracking"]
            result = review_once(line, rid, "REQUEST_INFO", [accepted["evidence_id"]])
            assert result["status"] == "NEED_INFO" and result["latest_eval"] == before["latest_eval"]
            data = pull(line, grant)
            assert data.is_success and data.content == original
            assert verify(data.content, env.exports.key.public_key())["files"]
            assert env.stamp_errors == 0 and env.assist.failures == 0
            injected = env.shadow_errors
    assert_stopped()
    # Starting healthy loops should drain the original work once, without replaying review.
    retry = stamp(line, "retry", eid)
    assert retry["request_id"] == pending["request_id"]
    with running(env):
        state = eventually(lambda: stamp(line, eid=eid), lambda s: s["state"] == "VERIFIED_SIMULATION")
        pairs = eventually(lambda: evaluator(line)["pairs"])
    assert_stopped()
    assert state["proof"]["verified"] and state["attempts"] == 2 and state["source"] == pending["source"]
    assert sum(p["production"]["eval_id"] == before["latest_eval"]["eval_id"] for p in pairs) == 1
    assert get(line, "returns/" + rid) == result
    # The next case version must hide the old photo without losing human corrections.
    assert assist(line, rid)["OCR"] is None
    historical = assist(line, rid, "/history/" + manual["task_id"])
    assert historical["manual"] == confirmed["manual"] and historical["analysis"] is None
    assert historical["record"]["status"] == "MANUAL" and historical["record"]["attempts"] == 0
    assert env.stamp_errors == env.shadow_errors == env.assist.failures == 0
    record["T18-02"] = dict(
        graph=503,
        received=True,
        retained_manual=True,
        queue="PAUSED",
        model="MANUAL",
        shadow_errors_injected=injected,
        stamp_before=failed["state"],
        stamp_after=state["state"],
        stamp_attempts=state["attempts"],
        first_phase_review=result["status"],
        review_writes=1,
        review_events=1,
        zip_reverified=True,
        retry_errors=[env.stamp_errors, env.shadow_errors],
    )


def test_T18_02_clean_background_and_stop(line, record, monkeypatch):
    env, _ = line
    _, req, _ = complete(line)
    eid = req["evidence_ids"][0]
    rid = req["return_id"]
    first = get(line, "returns/" + rid)
    with running(env):
        queued = stamp(line, "submit", eid)
        state = eventually(lambda: stamp(line, eid=eid), lambda s: s["state"] == "VERIFIED_SIMULATION")
        plan = eventually(lambda: evaluator(line), lambda s: bool(s["pairs"]))
        active = plan["pairs"][0]
        assert active["production"]["eval_id"] == first["latest_eval"]["eval_id"]
        assert active["prediction"]["score"] >= 60 and first["latest_eval"]["final_risk_score"] == 0
        assert state["proof"]["verified"] and state["attempts"] == 1 and state["source"] == queued["source"]
        policy = evaluator(line, "/control", dict(revision=plan["revision"], action="STOP"))
        assert policy["mode"] == "RULE"
        # Stopping experimental scores must avoid even calling the model on later cases.
        monkeypatch.setattr(shadow.model, "predict", dependencies_down)
        new = case(line, "-9016")[0]["return_id"]
        for kind, sample in (("OCR", "match"), ("COMPARE", "product")):
            assert photo(line, new, kind=kind, demo=sample)["status"] == "PENDING"
        tasks = eventually(
            lambda: assist(line, new),
            lambda s: all(s[k]["status"] != "PENDING" for k in ("OCR", "COMPARE")),
        )
        for name in ("OCR", "COMPARE"):
            assert tasks[name]["status"] == "READY" and tasks[name]["attempts"] == 1
        assert assist(line, new, "/graph")["nodes"]
        result = review_once(line, new, "REQUEST_INFO", [])
        assert result["status"] == "NEED_INFO"
        later = eventually(lambda: [p for p in evaluator(line)["pairs"] if p["case"] == new])
        assert len(later) == 1 and later[0]["prediction"] == dict(fallback="DISABLED")
        assert get(line, "returns/" + rid) == first
    assert_stopped()
    assert env.stamp_errors == env.shadow_errors == env.assist.failures == 0
    record["T18-02-clean"] = dict(
        stamp=state["state"],
        pair=True,
        shadow_errors=env.shadow_errors,
        stamp_errors=env.stamp_errors,
        assist_errors=env.assist.failures,
        workers_stopped=True,
        after_stop=dict(
            mode=policy["mode"],
            prediction=later[0]["prediction"],
            review=result["status"],
            ocr=tasks["OCR"]["status"],
            compare=tasks["COMPARE"]["status"],
            graph=True,
        ),
    )

"""H09 component checks on a disposable database and the actual analysis endpoints."""

import os
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta
from threading import Event, Lock
from types import SimpleNamespace

import httpx
import pytest

from core.common import now
from lab.cluster import temporary
from lab.runtime import laboratory
from lab.server import serve
from phase2 import ocr, vision
from phase3 import shadow, timeproof, timeproof_tsa
from phase3.runtime import running
from phase3.timeproof_legacy import project
from pilot import fault_runtime as runtime
from pilot import persist_archive as ar
from tests.p2_runtime import call, submit
from tests.p3_runtime import dependencies_down, eventually
from tests.p3_timeproof import call as stamp
from tests.test_service import key
from tests.test_workflow24 import case

COMPONENTS = ("queue", "model", "graph", "stamp")


@pytest.fixture(scope="module")
def line(tmp_path_factory):
    with (
        temporary() as pg,
        laboratory(pg, tmp_path_factory.mktemp("faults"), phase3=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, timeout=40, trust_env=False) as h,
    ):
        env.repo = SimpleNamespace(data={"faults": {"isolated": []}})
        env.freeze = Lock()  # Match the authenticated installation’s worker serialization.
        runtime.install(env)
        yield env, h


@pytest.fixture(autouse=True)
def monitor(line):
    env, _ = line
    signals = []

    def signal(component):
        env.repo.data["faults"]["isolated"].append(component)
        runtime.isolate(env, [component])
        # Publish completion only after the conversion transaction commits. The
        # raw lab HTTP endpoints do not acquire the installation gateway lock.
        signals.append(component)

    env.fault_signal = signal
    try:
        yield signals
    finally:
        env.repo.data["faults"]["isolated"] = []
        del env.fault_signal


def counters(env):
    with env.app.state.db.transaction("DEMO") as c:
        return [
            c.execute("select count(*) n from " + name).fetchone()["n"]
            for name in (
                "p2_task",
                "p2_delivery",
                "p2_vector",
                "p2_comparison",
                "p2_rel_scope",
                "p3_cursor",
                "p3_projection",
                "p3_timeproof",
                "return_case",
            )
        ]


@pytest.mark.parametrize("component", COMPONENTS)
def test_h09_local_probe_is_nonpublishing(line, component):
    env, _ = line
    before = counters(env)
    env.fault_signal(component)
    assert runtime.probe(env, component)
    assert counters(env) == before


@pytest.mark.parametrize("component", ["queue", "model"])
def test_h09_manual_photo_after_isolation(line, component):
    env, h = line
    b, _ = case(line, "h09-" + component)
    rid = b["return_id"]
    first = submit(line, rid)
    assert first["status"] == "PENDING"
    env.fault_signal(component)
    assert runtime.isolate(env, [component]) == 0
    view = call(line, rid)
    item = view["OCR"]
    assert not view["enabled"] and view["paused"] and view["graph_enabled"]
    assert item["status"] == "MANUAL" and item["revision"] == 2 and item["reason"] == "COMPONENT_ISOLATED"
    assert item["deadline_at"] is None
    assert h.get(item["picture"], headers=env.headers("lead")).content.startswith(b"\xff\xd8")
    env.assist.finish(first["task_id"], {"tracking": "late"}, None)
    assert call(line, rid)["OCR"] == item
    second = submit(line, rid, kind="COMPARE", demo="product")
    assert (
        second["status"] == "MANUAL"
        and second["reason"] == "COMPONENT_ISOLATED"
        and second["deadline_at"] is None
    )
    assert runtime.metrics(env)["manual"] >= 2
    correct = dict(
        task_id=item["task_id"],
        revision=item["revision"],
        tracking="IN-9016",
        seal="F-28",
        reason="现场核对",
    )
    accepted = call(line, rid, "/confirm", correct)
    env.repo.data["faults"]["isolated"] = []
    env.assist.process(item["task_id"])
    env.assist.finish(item["task_id"], {"tracking": "retired job"}, None)
    assert call(line, rid)["OCR"] == accepted
    assert not env.assist.due("OCR")


@pytest.mark.parametrize("kind", ["OCR", "COMPARE"])
def test_h09_model_outage_does_not_publish_result(line, kind, monitor, monkeypatch):
    env, _ = line
    rid = case(line, "-h09-fail-" + kind)[0]["return_id"]
    item = submit(line, rid, kind=kind, demo="match" if kind == "OCR" else "product")
    if kind == "OCR":
        monkeypatch.setattr(ocr, "recognize", dependencies_down)
    else:
        monkeypatch.setattr(vision, "analyze", dependencies_down)
    env.assist.process(item["task_id"])
    assert monitor == ["model"]
    assert runtime.probe(env, "model") is False
    state = call(line, rid)[kind]
    assert state["status"] == "MANUAL" and state["result"] is None and state["attempts"] == 0
    assert shadow.capture(env) == 0
    assert call(line, rid, "/graph")["provider"] == "networkx"


def test_h09_projection_fails_closed_to_authoritative_graph(line, monitor, monkeypatch):
    env, h = line
    rid = case(line, "-h09-graph")[0]["return_id"]
    before = call(line, rid, "/graph")
    enable = h.post(
        "/v3/migration", headers=env.headers("lead", key()), json=dict(action="CANARY", revision=0, rid=rid)
    )
    assert enable.status_code == 200, enable.text
    assert call(line, rid, "/graph")["provider"] == "projection"
    monkeypatch.setattr(env.graph_provider, "read", dependencies_down)
    fallback = call(line, rid, "/graph")
    assert fallback["provider"] == "networkx" and fallback["metrics"] == before["metrics"]
    assert monitor == ["graph"]
    assert not runtime.probe(env, "graph")
    monkeypatch.setattr(env.graph_provider, "query", lambda *_: pytest.fail("blocked provider was invoked"))
    assert call(line, rid, "/graph")["metrics"] == before["metrics"]
    assert monitor == ["graph"]
    assert call(line, rid)["enabled"]
    again = h.post(
        "/v3/migration", headers=env.headers("lead", key()), json=dict(action="CANARY", revision=2, rid=rid)
    )
    assert again.status_code == 409 and again.json()["code"] == "ANALYSIS_OFFLINE"


def test_h09_queue_failure_stops_dispatch_until_recovered(line, monitor, monkeypatch):
    env, _ = line
    monkeypatch.delenv("P2_REDIS_URL", raising=False)
    rid = case(line, "-h09-dispatch")[0]["return_id"]
    submit(line, rid)
    with monkeypatch.context() as mp:
        mp.setattr(env.assist, "due", dependencies_down)
        with running(env):
            eventually(lambda: monitor == ["queue"])
            assert not runtime.probe(env, "queue")
            assert call(line, rid)["OCR"]["status"] == "MANUAL"
            assert submit(line, rid, 1)["status"] == "MANUAL"
    assert runtime.probe(env, "queue")
    env.repo.data["faults"]["isolated"] = []
    fresh = submit(line, rid, 2)
    env.assist.process(fresh["task_id"])
    assert call(line, rid)["OCR"]["status"] == "READY"


def test_h09_timestamp_timeout_and_retry_with_same_request(line, monitor, monkeypatch):
    env, _ = line
    request = stamp(line, "submit")
    assert request["state"] == "QUEUED"
    with monkeypatch.context() as mp:
        mp.setattr(env.timeproof.tsa, "issue", dependencies_down)
        assert timeproof.run_once(env)
        assert not runtime.probe(env, "stamp")
    assert monitor == ["stamp"]
    before = stamp(line)
    assert before["state"] == "TSA_PENDING" and before["proof"] is None
    assert runtime.metrics(env)["stamps"] == 1
    retry = stamp(line, "retry")
    assert retry["request_id"] == request["request_id"]
    assert not timeproof.run_once(env)
    assert stamp(line)["attempts"] == 1
    assert runtime.probe(env, "stamp")
    env.repo.data["faults"]["isolated"] = []
    assert timeproof.run_once(env)
    assert not timeproof.run_once(env)
    done = stamp(line)
    assert done["state"] == "VERIFIED_SIMULATION" and done["attempts"] == 2
    assert done["request_id"] == request["request_id"] and runtime.metrics(env)["stamps"] == 0


@pytest.mark.parametrize("component", ["queue", "model", "graph", "stamp"])
def test_h09_nonselected_components_remain_available(line, component):
    env, _ = line
    env.fault_signal(component)
    assert runtime.blocked(env, component)
    assert all(not runtime.blocked(env, other) for other in COMPONENTS if other != component)
    assert env.assist.isolated() == (component in ("model", "queue"))


def test_h09_shadow_backend_unavailable_isolated_before_publishing(line, monitor, monkeypatch):
    env, _ = line
    case(line, "-h09-shadow")
    monkeypatch.setattr(shadow.model, "predict", lambda *_: dict(fallback="MODEL_UNAVAILABLE"))
    assert shadow.capture(env) == 0
    assert monitor == ["model"]
    assert not runtime.probe(env, "model")
    assert shadow.capture(env) == 0
    assert monitor == ["model"]


@pytest.mark.parametrize("kind", ["OCR", "COMPARE"])
def test_h09_inflight_result_after_recovery_cannot_publish(line, kind, monkeypatch):
    env, _ = line
    rid = case(line, "-h09-inflight-" + kind)[0]["return_id"]
    item = submit(line, rid, kind=kind, demo="match" if kind == "OCR" else "product")
    entered, release = Event(), Event()
    module, name = (ocr, "recognize") if kind == "OCR" else (vision, "analyze")
    original = getattr(module, name)

    def held(*args, **kwargs):
        result = original(*args, **kwargs)
        entered.set()
        if not release.wait(20):
            raise TimeoutError
        return result

    monkeypatch.setattr(module, name, held)
    before = counters(env)
    with ThreadPoolExecutor(max_workers=1) as pool:
        work = pool.submit(env.assist.process, item["task_id"])
        try:
            assert entered.wait(20)
            env.fault_signal("model")
            env.repo.data["faults"]["isolated"] = []
        finally:
            release.set()
        work.result(timeout=20)
    shown = call(line, rid)[kind]
    assert shown["status"] == "MANUAL" and shown["attempts"] == 0 and shown["result"] is None
    assert counters(env) == before


def test_h09_superseded_manual_task_not_counted_twice(line):
    env, _ = line
    rid = case(line, "-h09-reshoot")[0]["return_id"]
    env.fault_signal("queue")
    before = runtime.metrics(env)["manual"]
    submit(line, rid)
    replacement = submit(line, rid, 1)
    assert runtime.metrics(env)["manual"] == before + 1
    assert call(line, rid)["OCR"]["task_id"] == replacement["task_id"]


@pytest.mark.parametrize(
    ("field", "value"), [("paused", True), ("enabled", False), ("mode", "unavailable")]
)
def test_h09_queue_probe_rejects_disabled_backend(line, monkeypatch, field, value):
    env, _ = line
    monkeypatch.setattr(env.assist, field, value)
    assert runtime.probe(env, "queue") is False


def timestamp_env(keys):
    return SimpleNamespace(
        persistent=True,
        durable_key=keys,
        timeproof=SimpleNamespace(tsa=keys.timestamp()),
        repo=SimpleNamespace(data={"faults": {"isolated": ["stamp"]}}),
    )


def test_h09_expired_crl_can_rotate_while_stamp_worker_is_isolated(tmp_path, monkeypatch):
    keys = ar.Keys(tmp_path, os.urandom(32), True)
    with monkeypatch.context() as m:
        m.setattr(timeproof_tsa, "now", lambda: now() - timedelta(days=8))
        env = timestamp_env(keys)
    old = env.timeproof.tsa
    assert old.crl.next_update_utc < now()
    assert not timeproof.run_once(env)
    assert runtime.probe(env, "stamp")
    assert env.timeproof.tsa is not old and env.timeproof.tsa.crl.next_update_utc > now()
    assert runtime.blocked(env, "stamp") and not timeproof.run_once(env)
    snapshot = keys.file.read_bytes()
    assert runtime.probe(env, "stamp") and keys.file.read_bytes() == snapshot
    assert len(keys.values["retired"]) == 1
    assert ar.Keys(tmp_path, keys.key, False).timestamp().status() == env.timeproof.tsa.status()


def test_h09_stamp_rotation_keeps_old_proof_verifiable_after_restart(tmp_path, monkeypatch):
    keys = ar.Keys(tmp_path, os.urandom(32), True)
    view = project(*keys.legacy())
    env = timestamp_env(keys)
    old = env.timeproof.tsa
    imprint = view["manifest_sha256"]
    req = timeproof.query(imprint)
    response = old.issue(req)
    proof = old.verify(req, response, imprint, datetime.fromisoformat(view["received_at"]))
    record = dict(
        digest=imprint,
        policy=timeproof.POLICY,
        receipt_id=view["receipt_id"],
        evidence_id=view["evidence_id"],
        manifest_version=view["manifest_version"],
        state="VERIFIED_SIMULATION",
        query_der=req,
        response_der=response,
        verification=proof,
        root_der=old.root.public_bytes(timeproof.DER),
        issuer_der=old.signer.public_bytes(timeproof.DER),
        crl_der=old.crl.public_bytes(timeproof.DER),
    )
    with monkeypatch.context() as m:
        m.setattr(timeproof, "now", lambda: old.crl.next_update_utc)
        assert runtime.probe(env, "stamp")
    reopened = timestamp_env(ar.Keys(tmp_path, keys.key, False))
    assert reopened.timeproof.tsa.status() != old.status()
    assert timeproof.validate_stored(reopened, record, view)["verified"]


def test_h09_stamp_rotation_failure_preserves_active_identity_and_archive(tmp_path, monkeypatch):
    keys = ar.Keys(tmp_path, os.urandom(32), True)
    keys.renew()
    env = timestamp_env(keys)
    previous = env.timeproof.tsa
    raw = keys.file.read_bytes()
    state = deepcopy(keys.values)
    with monkeypatch.context() as m:
        m.setattr(timeproof, "now", lambda: previous.crl.next_update_utc)
        m.setattr(ar.os, "replace", dependencies_down)
        assert not runtime.probe(env, "stamp")
    assert runtime.blocked(env, "stamp") and env.timeproof.tsa is previous
    assert keys.values == state and keys.file.read_bytes() == raw
    assert not list(tmp_path.glob("*.part"))
    assert ar.Keys(tmp_path, keys.key, False).timestamp().status() == previous.status()
    assert timeproof.current_tsa(env) is previous

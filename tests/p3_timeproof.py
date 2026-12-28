import io
import json
import os
import zipfile
from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from asn1crypto import tsp

from core.common import Problem, now
from lab.cluster import temporary
from lab.replay import read
from lab.runtime import laboratory
from lab.server import serve
from phase3 import timeproof as api
from phase3.timeproof_check import check_bundle
from phase3.timeproof_legacy import DEMO_ID, old_station, project, rotation_check
from phase3.timeproof_tsa import DER, PEM, Simulation, query
from tests.p3_timeproof_wire import independent_verify
from tests.test_service import key
from tests.test_workflow24 import post, shipment


def save(name, obj):
    if root := os.getenv("P3_REPORT"):
        folder = Path(root) / "timeproof"
        folder.mkdir(exist_ok=True, parents=True)
        (folder / (name + ".json")).write_text(json.dumps(obj, indent=2, ensure_ascii=False), "utf8")


@pytest.fixture(scope="module")
def line(tmp_path_factory):
    with (
        temporary() as pg,
        laboratory(pg, tmp_path_factory.mktemp("proof"), phase3=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, timeout=25, trust_env=False) as h,
    ):
        post((env, h), "orders/events", read("02")["exchanges"][0]["body"], "adapter")
        yield env, h


def call(line, action="", eid=DEMO_ID, status=200, who="lead", idem=None):
    env, h = line
    if action == "export":
        r = h.get(api.PATH + "/" + eid + "/bundle", headers=env.headers(who))
    elif action:
        r = h.post(
            api.PATH, json=dict(action=action, evidence_id=eid), headers=env.headers(who, idem or key())
        )
    else:
        r = h.get(api.PATH, params={"evidence_id": eid}, headers=env.headers(who))
    assert r.status_code == status, (status, r.status_code, r.text[:250])
    return r.content if action == "export" and status == 200 else r.json()


def test_T17_01_delayed_recover_and_export(line, tmp_path):
    env, _ = line
    original = call(line)
    assert original["source"]["receipt_verified"] and original["proof"] is None
    call(line, "timeout", who="reviewer", status=403)
    call(line, who="reviewerB", status=404)
    idem = key()
    waiting = call(line, "timeout", idem=idem)
    assert (
        waiting["state"] == "TSA_PENDING"
        and waiting["source"] == original["source"]
        and not waiting["third_party"]
    )
    assert call(line, "timeout", idem=idem) == waiting
    call(line, "retry", idem=idem, status=409)
    call(line, "export", status=409)
    retry = call(line, "retry")
    assert retry["request_id"] == waiting["request_id"]
    assert api.run_once(env)
    assert not api.run_once(env)
    stamp = call(line)
    proof = stamp["proof"]
    assert (
        stamp["state"] == "VERIFIED_SIMULATION"
        and stamp["attempts"] == 2
        and stamp["source"] == waiting["source"]
    )
    assert proof["simulated"] and not proof["third_party"]
    capture = datetime.fromisoformat(stamp["source"]["captured_at"])
    received = datetime.fromisoformat(stamp["source"]["received_at"])
    assert capture < received <= datetime.fromisoformat(proof["issued_at"]) - timedelta(days=1)
    assert call(line, "mismatch")["history"][0]["result"] == "TSA_DIGEST"
    assert call(line, "verify")["history"][0]["result"] == "RECHECKED"
    call(line, "submit", status=409)
    call(line, "export", who="reviewer", status=403)
    data = call(line, "export")
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        assert set(z.namelist()) == {
            "root.pem",
            "root.der",
            "signer.der",
            "simulation.crl",
            "verification.json",
            "request.tsq",
            "response.tsr",
        }
        assert not any(b"PRIVATE KEY" in z.read(k) for k in z.namelist())
        assert sha256(z.read("response.tsr")).hexdigest() == proof["response_sha256"]
        q = z.read("request.tsq")
        assert stamp["source"]["evidence_id"].encode() not in q
        assert (
            tsp.TimeStampReq.load(q)["message_imprint"]["hashed_message"].native.hex()
            == proof["manifest_sha256"]
        )
        z.extractall(tmp_path)
    archive = tmp_path / "verification.zip"
    archive.write_bytes(data)
    offline = check_bundle(archive, proof["root_sha256"], proof["manifest_sha256"], received)
    assert offline["verified"] and offline["response_sha256"] == proof["response_sha256"]
    with pytest.raises(Problem, match="ROOT_CHANGED"):
        check_bundle(archive, "0" * 64, proof["manifest_sha256"], received)
    with pytest.raises(Problem, match="TSA_DIGEST"):
        check_bundle(archive, proof["root_sha256"], "1" * 64, received)
    assert independent_verify(tmp_path)
    (tmp_path / "request.tsq").write_bytes(query("2" * 64))
    assert not independent_verify(tmp_path)
    save(
        "delayed", dict(accepted=True, source=stamp["source"], proof=proof, openssl=True, wrong_query=False)
    )
    if dest := os.getenv("P3_REPORT"):
        (Path(dest) / "timeproof" / "proof.zip").write_bytes(data)


def test_T17_01_bad_provider_answers(tmp_path):
    tsa = Simulation()
    start = now() - timedelta(days=1)
    sha = "a" * 64
    q = query(sha)
    tsr = tsa.issue(q)
    assert tsa.verify(q, tsr, sha, start)["verified"]

    def expect(code, req=q, resp=tsr, expected=sha, when=start):
        with pytest.raises(Problem) as exc:
            tsa.verify(req, resp, expected, when)
        assert exc.value.code == code

    revoked = Simulation(revoked=True)
    with pytest.raises(Problem, match="TSA_REVOKED_OR_UNKNOWN"):
        revoked.verify(q, revoked.issue(q), sha, start)
    expect("TSA_NONCE", req=query(sha))
    expect("TSA_DIGEST", expected="b" * 64)
    expect("TSA_PENDING", resp=b"")
    expect("TSA_MALFORMED", resp=tsr[:-6])
    expect("TSA_CLOCK", when=now() + timedelta(days=2))
    expect("TSA_ISSUER", resp=Simulation().issue(q))
    bad = tsp.TimeStampReq.load(q)
    bad["req_policy"] = "1.2.3.4.5"
    expect("TSA_POLICY", req=bad.dump())
    bad = tsp.TimeStampReq.load(q)
    bad["message_imprint"]["hash_algorithm"] = {"algorithm": "sha384"}
    expect("TSA_ALGORITHM", req=bad.dump())
    msg = tsp.TimeStampResp.load(tsr)
    msg["status"]["status"] = "rejection"
    expect("TSA_REJECTED", resp=msg.dump())
    corrupted = tsr[:-1] + bytes([tsr[-1] ^ 1])
    expect("TSA_SIGNATURE", resp=corrupted)
    for name, raw in [
        ("request.tsq", q),
        ("response.tsr", corrupted),
        ("root.der", tsa.root.public_bytes(DER)),
        ("root.pem", tsa.root.public_bytes(PEM)),
    ]:
        (tmp_path / name).write_bytes(raw)
    assert not independent_verify(tmp_path)


def test_T17_04_legacy_bytes_unchanged():
    raw, packet, assets, keys = old_station()
    frozen = raw, deepcopy(packet)
    view = project(raw, packet, assets, keys)
    assert view["schema_version"] == "1.0" and view["projection_version"] == "1.1"
    assert view["monotonic_known"] is None and view["gap_count"] is None
    assert view["manifest_sha256"] == sha256(raw).hexdigest()
    assert frozen == (raw, packet)
    with pytest.raises(Problem, match="NON_CANONICAL"):
        project(raw + b" ", packet, assets, keys)
    with pytest.raises(Problem, match="UNSUPPORTED_MANIFEST"):
        project(raw.replace(b'"1.0"', b'"8.0"'), packet, assets, keys)
    with pytest.raises(Problem, match="RECEIPT_ASSET"):
        project(raw, packet, [], keys)
    save("old-manifest", view)


def test_T17_04_bound_phase1_receipt(line, monkeypatch):
    env, h = line
    eid, req, _ = shipment(line)
    initial = call(line, eid=eid)
    assert initial["source"]["schema_version"] == "1.1"
    assert initial["source"]["manifest_sha256"] == req["manifest_sha256"]
    call(line, "submit", eid)

    def timeout(_req):
        raise TimeoutError

    with monkeypatch.context() as mp:
        mp.setattr(env.timeproof.tsa, "issue", timeout)
        assert api.run_once(env)
    assert call(line, eid=eid)["state"] == "TSA_PENDING"
    call(line, "retry", eid)
    assert api.run_once(env)
    saved = call(line, eid=eid)
    assert saved["proof"]["verified"] and saved["source"] == initial["source"]
    assert saved["proof"]["manifest_sha256"] == req["manifest_sha256"]
    assert saved["source"]["receipt_id"] == req["receipt_id"]
    with env.app.state.db.transaction("DEMO") as c:
        assert bytes(
            c.execute("select canonical_manifest from evidence where evidence_id=%s", (eid,)).fetchone()[
                "canonical_manifest"
            ]
        )
    save("phase1-link", dict(source=saved["source"], attempts=saved["attempts"], state=saved["state"]))


def test_T17_05_rotation():
    example = old_station()
    result = rotation_check(example)
    assert result == dict(
        original="VALID",
        wrong="INVALID_SIGNATURE",
        unknown="UNTRUSTED_KEY",
        uncertain="KEY_INTERVAL_UNKNOWN",
    )
    save("key-rotation", result)

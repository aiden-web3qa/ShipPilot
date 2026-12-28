import json
import os
import time
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from core.common import Problem
from lab.cluster import temporary
from lab.runtime import laboratory
from lab.server import serve
from pilot import desk
from tests.test_pipeline import seed
from tests.test_station import packet, send, wait

ST = "ST-03"
RC = "RC-02"


@pytest.fixture(scope="module")
def line(tmp_path_factory):
    with (
        temporary() as owner,
        laboratory(owner, tmp_path_factory.mktemp("pilot"), pilot=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=60) as h,
    ):
        seed(env, h)
        yield env, h


def state(line, station=ST):
    env, h = line
    res = h.get("/pilot/state", params={"station": station}, headers=env.headers("lead"))
    assert res.status_code == 200, res.text
    return res.json()


def call(line, action, who="lead", status=200, station=ST, version=None, idem=None, **extra):
    env, h = line
    req = dict(
        station=station,
        revision=state(line, station)["revision"] if version is None else version,
        action=action,
        **extra,
    )
    r = h.post("/pilot/actions", headers=env.headers(who, idem or str(uuid4())), json=req)
    assert r.status_code == status, r.text[:280]
    return r.json()


def test_H04_blind_reading_denominators():
    assert desk.reading("NORMAL")["metrics"]["correct"] == 9
    assert desk.reading("MISREAD")["metrics"]["gross_errors"] == 2
    assert not desk.reading("MISREAD")["passed"]
    assert not desk.reading("DUPLICATE")["passed"]
    assert not desk.reading("MASK_LEAK")["passed"]


def test_H05_package_permissions():
    good = desk.handoff("NORMAL")
    assert good["passed"] and good["metrics"]["verified_files"] == 4
    assert not good["metrics"]["sent"]
    for v in ("WRONG_TARGET", "WRONG_HASH", "REVOKED"):
        assert not desk.handoff(v)["passed"]
    with pytest.raises(Problem):
        desk.checked("not-pinned")


def test_H04_timer_and_duplicate(line):
    initial = state(line)
    data = call(line, "VIEW", who="reviewer", participant=1)
    assert data["image"].startswith("data:image/png;base64,")
    body = dict(participant=1, token=data["token"], topic="WEIGHT", delta=50, basis="NET")
    assert call(line, "ANSWER", who="reviewer", status=409, **body)["code"] == "STILL_VISIBLE"
    time.sleep(5.05)
    assert call(line, "ANSWER", who="inspector", status=409, **body)["code"] == "WRONG_TRIAL"
    result = call(line, "ANSWER", who="reviewer", **body)
    assert result["correct"] and not result["field_signed"]
    call(line, "VIEW", who="reviewer", participant=1, status=409)
    after = state(line)
    assert after["reading"]["n"] == 1 and initial["revision"] == after["revision"]
    assert "image" not in after["reading"]


def test_H08_scope_and_replay(line):
    call(line, "ARM", who="reviewer", limit=1, status=403)
    call(line, "ARM", who="otherTenant", limit=1, status=404)
    call(line, "ARM", who="reviewerB", limit=1, status=403)
    call(line, "ARM", limit=True, status=422)
    call(line, "ARM", limit=1, release=True, status=422)
    call(line, "APPROVE", status=409)
    sid = state(line)["revision"]
    key = str(uuid4())
    first = call(line, "ARM", limit=1, idem=key, version=sid)
    same = call(line, "ARM", limit=1, idem=key, version=sid)
    assert first == same
    call(line, "ARM", limit=2, idem=key, version=sid, status=409)
    call(line, "STOP", version=sid, status=409)
    assert state(line, RC)["mode"] == "TRAINING"
    assert first["mode"] == "CHECKING"
    call(line, "REQUEST", status=409)


def test_H08_scan_stop_gate(line):
    env, h = line
    call(line, "ARM", limit=1)
    b = packet(h, env)
    r = send(h, env, b)
    assert r.status_code == 409 and r.json()["code"] == "PILOT_CLOSED"
    result = call(line, "CHECK", group="documents", scenario="WRONG_HASH")
    assert not result["checks"]["H05"]["passed"]
    call(line, "REQUEST", status=409)
    fail = call(line, "CHECK", group="equipment", scenario="WRONG_DEVICE")
    assert not fail["checks"]["H01"]["passed"]
    result = call(line, "CHECK", group="all", scenario="NORMAL")
    assert set(result["checks"]) == {f"H{i:02d}" for i in range(1, 10)}
    assert result["eligible"], result["blockers"]
    req = call(line, "REQUEST")
    call(line, "APPROVE", status=403)
    got = call(line, "APPROVE", who="both")
    assert req["mode"] == "PENDING" and got["mode"] == "LIMITED" and got["production_open"] is False
    start = send(h, env, b)
    assert start.status_code == 202, start.text
    assert send(h, env, b).json() == start.json()
    sid = start.json()["session_id"]
    wait(h, env, sid)
    assert state(line)["used"] == 1
    call(line, "STOP")
    assert state(line)["mode"] == "STOPPED"
    from tests.test_station import command, read

    env.supervisor.replay(sid, "standard")
    assert command(
        h, env, sid, "SET_TARE", packaging_g=180, ice_g=300, other_tare_g=0, tare_record_id="record1"
    ).is_success
    assert command(
        h, env, sid, "SEAL", weight_version=read(h, env, sid)["weight_version"], seal_ref="S-03"
    ).is_success
    env.supervisor.replay(sid, "unload")
    assert wait(h, env, sid, "SEALED")["net_g"] == 1800
    assert send(h, env, packet(h, env)).status_code == 409
    report = h.get("/pilot/report", params={"station": ST}, headers=env.headers("lead"))
    assert report.status_code == 200
    data = report.json()
    assert not data["report"]["production_open"] and len(data["report"]["events"]) >= 6
    assert "OUT-0081" not in report.text
    if root := os.getenv("PILOT_REPORT"):
        out = Path(root)
        out.mkdir(exist_ok=True, parents=True)
        (out / "gate.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf8")

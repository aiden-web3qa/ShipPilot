"""Paired evaluation checks; no customer data, production writes or external infrastructure."""

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import psycopg
import pytest

from core.common import Problem
from core.db import isolated
from lab.cluster import temporary
from lab.replay import read
from lab.runtime import laboratory
from lab.server import serve
from phase3 import shadow
from phase3 import shadow_metrics as m
from phase3 import shadow_model as model
from tests.test_delivery30 import complete, download, export, pull
from tests.test_service import key
from tests.test_workflow24 import case, get, post


def save(name, data):
    if folder := os.getenv("P3_REPORT"):
        d = Path(folder) / "shadow"
        d.mkdir(exist_ok=True, parents=True)
        (d / (name + ".json")).write_text(
            json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False), "utf8"
        )


def test_T16_02_cutoff_and_model():
    moment = datetime(2026, 10, 1, tzinfo=UTC)
    group = "DEMO"
    early = {**model.demo(1), "time": moment, "group": group}
    late = {**model.demo(2), "time": moment + timedelta(days=32), "group": group}
    years = moment + timedelta(days=60)
    allocated = model.partition([early, late], moment + timedelta(days=15), years)
    assert not allocated["train"] and len(allocated["valid"]) == 1 and len(allocated["excluded"]) == 1
    before = dict(
        lines=[dict(category="BERRY", requested=1, qty=1)],
        scope="REFUND_ONLY",
        stage="APPLICATION",
        comparison={},
        facts=[],
        inspections=[],
    )
    future = dict(
        before, comparison={"points": 25}, facts=[{"code": "T01"}], inspections=[{"result": "abuse"}]
    )
    assert model.features(before) == model.features(future)
    assert model.features(dict(future, stage="AFTER_INSPECTION")) != model.features(before)
    pred = model.predict(before)
    assert pred["score"] >= 60 and pred["iforest_score"] < 0
    assert len(pred["top"]) == 3
    assert sum(c["delta"] for c in pred["top"]) + pred["other"] + pred["base"] == pytest.approx(pred["raw"])
    assert model.predict(before)["score"] == pred["score"]
    assert model.predict(dict(before, stage="OTHER"))["fallback"] == "SCENE"
    report = model.experiment()
    assert report["status"] == "HOLD" and report["model"] and report["coverage"]["matched"] > 0
    manifest = model.manifest()
    for field in ("group", "duplicate", "order"):
        train, valid, test = ({row[field] for row in manifest[b]} for b in ("train", "valid", "test"))
        assert not (train & valid or train & test or valid & test)
    assert len(report["blind_draws"]) == 600
    assert sum(r["selected"] for r in report["blind_draws"]) == report["coverage"]["reviewed"]
    save("split", manifest)
    save("blind-sample", report["blind_draws"])
    save("training", {k: v for k, v in report.items() if k != "blind_draws"})
    save("explanation", pred)


def test_T16_02_matrix_and_sampling():
    x = m.example()
    assert (x["tp"], x["fn"], x["fp"], x["tn"]) == (16, 4, 9, 171)
    assert (x["precision"], x["recall"], x["fpr"], x["rate"]) == (0.64, 0.8, 0.05, 0.125)
    cases = m.examples()
    cases[-1]["chance"] = 0.25
    s = m.compare(cases)
    assert s["candidate"]["tn"] == 171 and s["weighted"]["tn"] == 174
    assert s["candidate"]["logistics_n"] and s["candidate"]["review_per_100"] > 12.5
    assert s["status"] == "HOLD"
    save("matrix", x)
    save("sampling", s)


def test_T16_04_incomplete_evidence():
    rows = m.examples()
    rows[50]["chance"] = 0
    s = m.compare(rows)
    assert "BLIND_COVERAGE" in s["reasons"] and not s["generalizable"] and s["status"] == "HOLD"
    none = m.compare([dict(r, label="NORMAL", candidate=0) for r in m.examples()])
    assert none["candidate"]["recall"] is None and none["candidate"]["precision"] is None
    assert "NO_DENOMINATOR" in none["reasons"] and none["status"] == "HOLD"
    missing = m.compare([dict(r, label=None, unknown="APPEAL_OPEN") for r in m.examples()])
    assert missing["coverage"]["unknown"]["APPEAL_OPEN"] == 200 and missing["status"] == "HOLD"
    damaged = m.examples()
    damaged[0]["candidate_sha"] = "different"
    assert m.compare(damaged)["coverage"]["unmatched"] == 1
    with pytest.raises(Problem):
        m.compare(m.examples() + m.examples()[:1])
    save("incomplete", dict(zero_chance=s, no_labels=missing, no_denominator=none))


def test_T16_03_stable_cohorts_and_failure():
    assert m.cohort("A", "X") == m.cohort("A", "X")
    groups = {m.cohort("A", str(i)) for i in range(2000)}
    assert groups == set(range(100))
    gate = m.rehearse()
    assert gate["stages"] == [5, 20, 50, 0]
    assert gate["status"] == "RULE" and gate["reason"] == "FALSE_POSITIVES"
    assert gate["sticky"] and gate["holdout"]
    save("rollback", gate)


@pytest.fixture(scope="module")
def lab(tmp_path_factory):
    with (
        temporary() as pg,
        laboratory(pg, tmp_path_factory.mktemp("shadow"), phase3=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=45) as h,
    ):
        yield env, h


def api(lab, suffix="", body=None, status=200, who="evaluator", idem=None):
    env, h = lab
    url = "/v3/shadow" + suffix
    r = (
        h.get(url, headers=env.headers(who))
        if body is None
        else h.post(url, json=body, headers=env.headers(who, idem or key()))
    )
    assert r.status_code == status, (status, r.status_code, r.text[:300])
    return r.json()


def test_T16_01_and_T16_05_high_shadow_only(lab):
    env, h = lab
    post(lab, "orders/events", read("02")["exchanges"][0]["body"], "adapter")
    _, req, _ = complete(lab)
    rid = req["return_id"]
    pre = get(lab, "returns/" + rid)
    assert pre["latest_eval"]["final_risk_score"] == 0
    job = export(lab, req)
    assert job["status"] == "READY", (job["status"], job.get("blocking_reasons"))
    link = download(lab, job)
    original = pull(lab, link).content
    assert original.startswith(b"PK")
    before = get(lab, "returns")
    notifications = get(lab, "events")

    def rows():
        with env.app.state.db.transaction("DEMO") as c:
            return [
                c.execute("select count(*) n from " + table).fetchone()["n"]
                for table in ("evaluation", "assignment", "outbox", "case_action", "hold", "export_job")
            ]

    counts = rows()
    assert shadow.capture(env) >= 1
    assert shadow.capture(env) == 0
    current = api(lab)
    scores = api(lab, "/capture", {})
    assert scores["added"] == 0
    sel = next(i for i in current["pairs"] if i["case"] == rid)
    assert sel["prediction"]["score"] >= 60 and sel["production"]["score"] == 0
    assert sel["eval_id"] != sel["production"]["eval_id"]
    assert sel["input_sha256"] == pre["latest_eval"]["input_sha256"]
    assert sel["cutoff_at"] == pre["latest_eval"]["cutoff_at"]
    assert sel["prediction"]["recommendation"] == "MANUAL_REVIEW"
    assert api(lab)["pairs"] == current["pairs"]
    assert get(lab, "returns/" + rid) == pre
    assert get(lab, "returns")["items"] == before["items"]
    assert not get(lab, "events?cursor=" + notifications["resume_cursor"])["items"]
    assert pull(lab, link).content == original
    assert rows() == counts
    api(lab, who="reviewer", status=403)
    api(lab, who="lead", status=403)
    with env.app.state.db.transaction("DEMO") as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute("select * from p3_shadow_pair")
    with isolated(env.dsns["shadow"], "T2", "ship_shadow") as c:
        assert c.execute("select count(*) n from p3_shadow_pair").fetchone()["n"] == 0
    with (
        isolated(env.dsns["shadow"], "DEMO", "ship_shadow") as c,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        c.execute("select * from outbox")
    save(
        "side-effects",
        dict(
            production=0,
            shadow=sel["prediction"]["score"],
            paired=True,
            counts=counts,
            notify=0,
            queue_unchanged=True,
            detail_unchanged=True,
            export_identical=True,
        ),
    )


def test_T16_02_label_revisions(lab):
    env, _ = lab
    rec, _ = case(lab, "labelreg")
    api(lab, "/capture", {})
    pair = next(p for p in api(lab)["pairs"] if p["case"] == rec["return_id"])
    body = dict(
        eval_id=pair["eval_id"],
        previous=0,
        label=None,
        reason="APPEAL_OPEN",
        reference="",
        platform="REFUND_GRANTED",
    )
    idem = key()
    first = api(lab, "/labels", body, idem=idem)
    assert api(lab, "/labels", body, idem=idem) == first and first["label"] is None
    api(lab, "/labels", dict(body, label="NORMAL"), 409, idem=idem)
    api(lab, "/labels", body, 409)
    valid = dict(body, previous=1, label="LOGISTICS_DAMAGE", reason="CONFIRMED", reference="QC-01")
    api(lab, "/labels", dict(valid, reference=""), 422)
    revised = api(lab, "/labels", valid)
    assert revised["revision"] == 2
    with isolated(env.dsns["shadow"], "DEMO", "ship_shadow") as c:
        assert (
            shadow.labels(c, pair["eval_id"], datetime.fromisoformat(first["effective_at"]))["label"]
            is None
        )
    assert (
        next(p for p in api(lab)["pairs"] if p["case"] == rec["return_id"])["label"]["label"]
        == "LOGISTICS_DAMAGE"
    )
    api(lab, "/labels", dict(body, previous=2, reason="REVOKED"))
    save("labels", [first, revised])


def test_T16_03_rollback_and_continue(lab):
    env, _ = lab
    initial = api(lab)
    old = initial["pairs"]
    api(lab, "/control", dict(revision=initial["revision"], action="ADVANCE"), 409)
    stop = dict(revision=initial["revision"], action="STOP")
    state = api(lab, "/control", stop)
    assert state["mode"] == "RULE"
    api(lab, "/control", stop, 409)
    new, _ = case(lab, "afterstop")
    assert shadow.capture(env) >= 1
    last = api(lab)
    pair = next(p for p in last["pairs"] if p["case"] == new["return_id"])
    assert pair["prediction"]["fallback"] == "DISABLED"
    assert (
        pair["production"]["score"]
        == get(lab, "returns/" + new["return_id"])["latest_eval"]["final_risk_score"]
    )
    assert last["pairs"][-len(old) :] == old
    resume = api(lab, "/control", dict(revision=state["revision"], action="SHADOW"))
    assert resume["mode"] == "SHADOW"
    assert not shadow.capture(env)
    assert api(lab, "/report")["status"] == "HOLD"


def test_T16_04_unreviewed_and_mismatched_cases():
    rows = m.examples()
    rows[0]["mature"] = False
    rows[1]["appeal_open"] = True
    rows[2]["revoked"] = True
    rows[3]["selected"] = False
    rows[4]["candidate_cutoff"] = "OTHER"
    rows[5]["candidate_stage"] = "AFTER_INSPECTION"
    rows[6]["chance"] = None
    report = m.compare(rows)
    assert report["coverage"]["reviewed"] == 193
    assert report["coverage"]["unmatched"] == 2
    assert report["coverage"]["unknown"] == dict(
        IMMATURE=1, APPEAL_OPEN=1, REVOKED=1, NOT_SELECTED=1, UNSAMPLED=1
    )
    assert report["status"] == "HOLD"
    assert m.summary([dict(rows[25], production=70, candidate=70, threshold=80)], "production")["fp"] == 1
    assert m.summary([dict(rows[25], production=70, candidate=70, threshold=80)])["fp"] == 0


def test_T16_03_stop_before_switch_and_missing_values():
    good = m.rehearse()["history"][0]["observations"]
    cases: list[tuple[dict, str]] = [
        (dict(n=0), "MISSING_METRIC"),
        (dict(wait_minutes=420), "BACKLOG"),
        (dict(complaints=2), "HARM"),
        (dict(explainable=False), "INVALID_INPUT"),
        (dict(recall_delta=-0.04), "RECALL"),
        (dict(authorized=False), "INVALID_INPUT"),
    ]
    for update, why in cases:
        assert m.next_stage(20, dict(good, **update)) == (0, why)
    assert m.next_stage(20, dict(good, mature=False)) == (20, "WAIT")
    assert model.predict({}, drift=True)["fallback"] == "DRIFT"
    assert model.predict({}, "changed")["fallback"] == "FEATURE_VERSION"

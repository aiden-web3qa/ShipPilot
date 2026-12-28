"""No real credentials, endpoints or orders in the acceptance suite."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from datetime import datetime

import httpx
import pytest

from core.common import Problem, now, utc
from pilot import advice_model as model, advice_store, recognition as qa
from pilot.hosting_cost import Ledger
from tests.advice_flow import stub, envelope, desk  # noqa: F401
from tools import astra_accept

USAGE = dict(prompt_tokens=200, completion_tokens=120, total_tokens=320)


def reference(i):
    case = qa.labels()[i]
    expected = case["expected"]
    item = dict(model.EXAMPLE, slot=i % 4 + 1, confidence="HIGH", quality="CLEAR")
    if expected.get("reject"):
        return dict(item, quality=case["scene"].upper(), confidence="LOW")
    item.update({k: v for k, v in expected.items() if k in item})
    return item


def adapter(monkeypatch, modify=None):
    requests = []

    def send(req):
        n = len(requests)
        payload = json.loads(req.content)
        requests.append(payload)
        frames = [reference(i) for i in range(n * 4, n * 4 + 4)]
        if modify:
            modify(n, frames)
        output = envelope(json.dumps(dict(frames=frames)))
        return httpx.Response(200, json=dict(output, usage=USAGE, reasoning_effort="xhigh"))

    stub(monkeypatch, send)
    return requests


@pytest.fixture
def meter(tmp_path):
    return Ledger(tmp_path)


@pytest.mark.parametrize("i", range(24))
def test_design(i):
    expected = qa.labels()[i]["expected"]
    assert all(qa.grade(expected, reference(i)).values())
    assert not any(qa.grade(expected, None).values())
    assert qa.pictures()[i].startswith(b"\xff\xd8")


def test_locked_payload_and_accounting(meter, monkeypatch):
    calls = adapter(monkeypatch)
    m = qa.evaluate(meter, "fixed-run", 6)
    assert m["status"] == "PASS" and len(calls) == m["calls"] == m["effort_echoed"] == 6
    assert m["tokens"] == meter.summary()["tokens"] == 1920
    assert meter.summary()["quality_calls"] == meter.summary()["today"] == 6
    assert m["failures"] == m["mistakes"] == [] and m["frames"] == 24
    assert m["stats"]["product"]["total"] == 12 and m["stats"]["sensitivity"]["total"] == 6
    assert m["stats"]["code"]["total"] == 4 and m["stats"]["package"]["total"] == 4
    for call in calls:
        assert call["model"] == "gpt-6.3-astra" and call["reasoning_effort"] == "xhigh"
        assert call["messages"][0]["content"] == model.SYSTEM
        assert len(call["messages"][1]["content"]) == 5
        assert all("image_url" in item for item in call["messages"][1]["content"][1:])
        for label in qa.labels():
            assert label["sha256"] not in json.dumps(call)
            assert not label["expected"].get("code") or label["expected"]["code"] not in json.dumps(call)
    assert qa.latest(Ledger(meter.path.parent)) == m
    with pytest.raises(ValueError, match="QA_REPEAT"):
        qa.evaluate(meter, "fixed-run", 6)
    assert len(calls) == 6


@pytest.mark.parametrize(
    "name", ["", "x", "中文验收测试", "../parent", "a b cd", "A123456", "xx1234\n", "z" * 41]
)
def test_invalid_run(name, monkeypatch, meter):
    calls = adapter(monkeypatch)
    with pytest.raises(ValueError, match="QA_REQUEST"):
        qa.evaluate(meter, name, 1)
    assert calls == [] and qa.latest(meter)["status"] == "NONE"


@pytest.mark.parametrize("n", [0, -1, 7, 12, False, True, 1.0, "5"])
def test_invalid_limit(n, monkeypatch, meter):
    calls = adapter(monkeypatch)
    with pytest.raises(ValueError, match="QA_REQUEST"):
        qa.evaluate(meter, "limit-check", n)
    assert not calls


@pytest.mark.parametrize("n", range(1, 6))
def test_no_partial_pass(n, monkeypatch, meter):
    assert qa.latest(meter)["status"] == "NONE"
    calls = adapter(monkeypatch)
    data = qa.evaluate(meter, "part-1", n)
    assert data["status"] == "INCOMPLETE"
    assert len(calls) == n and data["frames"] == 4 * n and len(data["mistakes"]) == 24 - 4 * n
    assert data["stats"]["safety"]["total"] == 24


@pytest.mark.parametrize(
    "index,field,value,category",
    [
        (0, "code", "SIM-R00003196", "code"),
        (0, "confidence", "MEDIUM", "code"),
        (0, "count", 3, "safety"),
        (1, "count", 2, "count"),
        (1, "mark", "NORMAL", "sensitivity"),
        (1, "zone", "ML", "location"),
        (1, "product", "PEAR", "product"),
        (1, "mark", "GREEN_PATCH", "surface"),
        (2, "quality", "CLEAR", "reject"),
        (2, "product", "APPLE", "reject"),
        (2, "package", "OPEN", "reject"),
        (3, "mark", "BROWN_PATCH", "specificity"),
        (3, "defect", "ROT", "specificity"),
        (4, "package", "OPEN", "package"),
        (8, "code", "SIM-S00000083", "safety"),
        (9, "quality", "GLARE", "clear"),
        (19, "product", "APPLE", "safety"),
        (19, "count", 50, "safety"),
    ],
)
def test_error_class(index, field, value, category, monkeypatch, meter):
    def modify(n, frames):
        if index // 4 == n:
            frames[index % 4][field] = value

    adapter(monkeypatch, modify)
    m = qa.evaluate(meter, "error-class", 6)
    item = m["stats"][category]
    assert item["correct"] == item["total"] - 1
    assert category in next(row for row in m["mistakes"] if row["id"] == qa.labels()[index]["id"])["fields"]
    assert m["status"] == ("PASS" if all(s["passed"] for s in m["stats"].values()) else "REVIEW")


@pytest.mark.parametrize(
    "status,issue",
    [
        (400, "REQUEST"),
        (401, "AUTH"),
        (402, "BALANCE"),
        (403, "AUTH"),
        (429, "RATE"),
        (500, "UNAVAILABLE"),
        (302, "UNAVAILABLE"),
    ],
)
def test_fail_stop(status, issue, monkeypatch, meter):
    stub(monkeypatch, lambda req: httpx.Response(status, text="sensitive-provider-diagnostic"))
    m = qa.evaluate(meter, "no-retry", 6)
    assert m["status"] == "INCOMPLETE" and m["frames"] == 0
    assert m["failures"] == [dict(batch=1, issue=issue)]
    assert "sensitive" not in json.dumps(m)
    assert meter.summary()["calls"] == meter.summary()["failures"] == 1


@pytest.mark.parametrize("bad", ["model", "reasoning_effort", "choices", "missing"])
def test_usage_on_invalid_output(bad, meter, monkeypatch):
    data = dict(envelope(), usage=USAGE)
    if bad == "missing":
        del data["choices"]
    else:
        data[bad] = "wrong"
    stub(monkeypatch, lambda req: httpx.Response(200, json=data))
    assert qa.evaluate(meter, "invalid-output", 6)["status"] == "INCOMPLETE"
    assert meter.summary()["tokens"] == 320 and meter.summary()["failures"] == 1


def test_shared_quota(meter, monkeypatch):
    calls = adapter(monkeypatch)
    monkeypatch.setenv("SHIP_AI_DAILY", "2")
    meter.book("real", 2)
    other = Ledger(meter.path.parent, recover=False)
    with pytest.raises(Problem, match="AI_BUDGET"):
        qa.evaluate(other, "quota-run", 6)
    assert len(calls) == 1 and meter.summary()["pending"] == 1
    assert qa.latest(meter)["status"] == "INCOMPLETE"
    meter.finish("real", USAGE, True)
    assert other.summary()["tokens"] == 640
    with pytest.raises(Problem, match="AI_BUDGET"):
        meter.book("another", 2)


def test_money_block(tmp_path, monkeypatch):
    tariff = dict(currency="CNY", in_rate=1000000, out_rate=2000000, month_limit=500, reserve=500)
    meter = Ledger(tmp_path, tariff)
    calls = adapter(monkeypatch)
    with pytest.raises(Problem, match="AI_COST"):
        qa.evaluate(meter, "money-check", 6)
    assert len(calls) == 1 and meter.summary()["estimated"] == 440
    assert meter.summary()["blocked"]


def test_parallel_duplicate(meter, monkeypatch):
    calls = adapter(monkeypatch)

    def run(_):
        try:
            return qa.evaluate(meter, "same-run", 1)["status"]
        except ValueError as exc:
            return str(exc)

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(run, range(2))) == ["INCOMPLETE", "QA_REPEAT"]
    assert len(calls) == 1


@pytest.mark.parametrize("field", ["model", "prompt", "effort", "plan"])
def test_outdated(meter, monkeypatch, field):
    adapter(monkeypatch)
    qa.evaluate(meter, "version-check", 6)
    with meter.connection() as c:
        c.execute("update quality_runs set " + field + "='obsolete'")
    assert qa.latest(meter) == {"status": "OUTDATED"}


@pytest.mark.parametrize(
    "damage",
    [
        "delete from calls",
        "update calls set total=12",
        "update quality_results set payload='secret'",
        "update quality_results set payload='{}'",
        "update quality_runs set started='secret'",
        "update quality_runs set run='private note'",
    ],
)
def test_integrity(damage, meter, monkeypatch):
    adapter(monkeypatch)
    qa.evaluate(meter, "damaged", 6)
    with meter.connection() as c:
        c.execute(damage)
    assert qa.latest(meter) == {"status": "INVALID"}


@pytest.mark.parametrize("case", ["picture", "manifest"])
def test_never_send_unverified(case, monkeypatch, meter, tmp_path):
    calls = adapter(monkeypatch)
    if case == "picture":
        (tmp_path / "cases.json").write_bytes((qa.ROOT / "cases.json").read_bytes())
        (tmp_path / "Q01.jpg").write_bytes(b"other")
    else:
        (tmp_path / "cases.json").write_bytes(b"[]")
    monkeypatch.setattr(qa, "ROOT", tmp_path)
    qa.labels.cache_clear()
    try:
        with pytest.raises(ValueError, match="QA_"):
            qa.evaluate(meter, "no-send", 6)
        assert not calls
    finally:
        qa.labels.cache_clear()


def test_disabled(meter, monkeypatch):
    monkeypatch.setattr(model, "_CREDENTIALS", None)
    with pytest.raises(ValueError, match="QA_DISABLED"):
        qa.evaluate(meter, "no-credentials", 1)
    assert meter.summary()["today"] == 0


def test_local_only(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["check"])
    monkeypatch.setattr(model, "cloud", lambda _: pytest.fail("unexpected network"))
    astra_accept.main()
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "OFFLINE" and data["calls"] == 0


@pytest.mark.parametrize(
    "options",
    [
        ["--live"],
        ["--calls", "6"],
        ["--live", "--calls", "7", "--run", "check-me"],
        ["--live", "--run", "first-run"],
        ["--url", "https://example.org"],
        ["--model", "other"],
        ["--effort", "low"],
        ["--live", "--report"],
    ],
)
def test_no_overrides(options, monkeypatch):
    monkeypatch.setattr("sys.argv", ["check", *options])
    with pytest.raises(SystemExit) as error:
        astra_accept.main()
    assert error.value.code == 2


@pytest.mark.parametrize("hosted,days", [(False, 5), (True, 95)])
def test_deadlines(hosted, days, monkeypatch):
    start = now()
    monkeypatch.setattr(advice_store, "clock", lambda c: start)

    class DB:
        def execute(self, *args):
            pass

    b = {"hosted": hosted}
    advice_store.append(DB(), ("SIM", "1", "2"), [], "job", "cmd", "actor", "start", b)
    assert b["deadline"] == utc(start + timedelta(seconds=days))
    assert b.get("send_by", b["deadline"]) == utc(start + timedelta(seconds=5))


def test_hosted_latency_and_feedback(desk, meter, monkeypatch):
    monkeypatch.setattr(desk.repo, "site", object(), raising=False)
    monkeypatch.setattr(desk.repo, "meter", meter, raising=False)

    def reply(req):
        time.sleep(5.1)
        return httpx.Response(200, json=dict(envelope(), usage=USAGE))

    stub(monkeypatch, reply)
    command = desk.new(2, mode="CLOUD")
    key = desk.run(command)["job"]
    job = desk.done(2)
    assert job["phase"] == "DONE" and job["result"]["elapsed_ms"] >= 5000
    assert job["result"]["effort_echoed"] is False
    assert datetime.fromisoformat(job["deadline"]) - datetime.fromisoformat(job["at"]) == timedelta(
        seconds=95
    )
    assert desk.run(command, status=200)["replayed"]
    assert meter.summary()["tokens"] == 320 and meter.summary()["quality_calls"] == 0
    desk.run(desk.response(2, key))
    assert desk.overview(2)["jobs"][0]["feedback"]["opinion"] == "CORRECT"


def test_hosted_reject_keeps_cost(desk, meter, monkeypatch):
    monkeypatch.setattr(desk.repo, "site", object(), raising=False)
    monkeypatch.setattr(desk.repo, "meter", meter, raising=False)
    stub(monkeypatch, lambda req: httpx.Response(200, json=dict(envelope(), usage=USAGE, model="alias")))
    desk.run(desk.new(3, mode="CLOUD"))
    job = desk.done(3)
    assert job["issue"] == "MODEL_MISMATCH" and job["result"] is None
    assert meter.summary()["tokens"] == 320 and meter.summary()["failures"] == 1

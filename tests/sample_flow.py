"""Isolated fixture only. No customer images, provider credentials or external requests."""

import base64
import io
import time
from uuid import uuid4
from threading import Event
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from PIL import Image, PngImagePlugin
from core.common import Problem
from lab.cluster import temporary
from pilot import advice_model as model, sample_api, sample_rules as rules, sample_store, persist_pg
from pilot.hosting_cost import Ledger
from tests import advice_flow
from tests.recognition_flow import USAGE
from tools import special_accept

desk = advice_flow.desk

TRUTH = dict(quality="CLEAR", product="APPLE", count=1, mark="NORMAL", zone="UNKNOWN", package="UNKNOWN")
FRAME = dict(model.EXAMPLE, **TRUTH, confidence="HIGH", slot=1)
AREA = [0, 0, 100, 100]


def picture(n):
    f = io.BytesIO()
    meta = PngImagePlugin.PngInfo()
    meta.add_text("Description", "NO-SOURCE-METADATA")
    Image.new("RGB", (300, 220), (n, 130, 61)).save(f, format="PNG", pnginfo=meta)
    return dict(image=base64.b64encode(f.getvalue()).decode(), masks=[], crop=AREA)


def fetch(desk, sid=None, role="manage", status=200, **q):
    if sid:
        q["sid"] = sid
    resp = desk.c[role].get("/samples/state", params=q)
    assert resp.status_code == status, (resp.status_code, resp.text[:90])
    assert "no-store" in resp.headers.get("cache-control", "")
    return resp.json()


def send(desk, act, role="manage", status=200, cmd=None, **data):
    key = cmd or str(uuid4())
    resp = desk.c[role].post(
        "/samples/actions", json=dict(action=act, command_id=key, **data), headers={"Idempotency-Key": key}
    )
    assert resp.status_code == status, (resp.status_code, resp.text[:90])
    return resp.json()


def upload(n, **data):
    region = picture(n)
    return dict(
        dict(
            kind="DEMO",
            stage="SHIP",
            cohort=f"LOT-{n:010X}",
            permit="DEMO",
            masked=True,
            consent=True,
            cloud=False,
            region=region,
            fingerprint=rules.preview(rules.sanitize(region))["fingerprint"],
        ),
        **data,
    )


def add(desk, n, **data):
    return send(desk, "add", **upload(n, **data))["sid"]


def ready(desk, n, cloud):
    sid = add(desk, n, cloud=cloud)
    send(desk, "label", sid=sid, revision=1, truth=TRUTH)
    send(desk, "label", role="risk", sid=sid, revision=2, truth=TRUTH)
    item = fetch(desk, sid)["item"]
    assert item["state"] == "READY" and item["truth"] == TRUTH
    return dict(sid=sid, revision=3, confirm=True, fingerprint=item["fingerprint"])


def finish(desk, sid):
    until = time.monotonic() + 10
    while time.monotonic() < until:
        item = fetch(desk, sid)["item"]
        if item["result"]["status"] != "RUNNING":
            return item
        time.sleep(0.1)
    raise AssertionError("sample worker timeout")


def test_lifecycle(desk):
    assert fetch(desk, kind="REAL")["total"] == 0
    initial = fetch(desk)
    assert initial["manager"] and not initial["seeded"]
    cmd = str(uuid4())
    seed = send(desk, "seed", cmd=cmd)
    assert send(desk, "seed", cmd=cmd) == dict(seed, replayed=True)
    assert send(desk, "seed", status=409)["code"] == "SAMPLE_SEEDED"
    view = fetch(desk, seed["sid"], role="risk")
    assert view["total"] == 12 and view["counts"] == {"READY": 12} and not view["manager"]
    assert {r["permit"] for r in view["rows"]} == {f"H{i:02}" for i in range(1, 13)}
    assert all("image" not in r and r["partition_name"] == "TEST" for r in view["rows"])
    assert view["item"]["image"] and view["item"]["history"][0]["action"] == "seed"
    assert fetch(desk, kind="REAL")["total"] == 0
    assert fetch(desk, seed["sid"], kind="REAL", status=404)["code"] == "SAMPLE_UNKNOWN"


def test_review(desk):
    b = upload(10)
    response = desk.c["manage"].post("/samples/preview", json=b["region"])
    assert response.status_code == 200 and response.json()["fingerprint"] == b["fingerprint"]
    cmd = str(uuid4())
    sid = send(desk, "add", cmd=cmd, **b)["sid"]
    assert send(desk, "add", cmd=cmd, **b)["replayed"]
    assert send(desk, "add", cmd=cmd, status=409, **dict(b, cloud=True))["code"] == "SAMPLE_CONFLICT"
    assert send(desk, "add", status=409, **b)["code"] == "SAMPLE_DUPLICATE"
    send(desk, "label", sid=sid, revision=1, truth=TRUTH)
    assert fetch(desk, sid)["item"]["mine"]
    second = fetch(desk, sid, role="risk")["item"]
    assert not second["mine"] and not second["votes"] and not second["truth"]
    assert send(desk, "label", sid=sid, revision=2, truth=TRUTH, status=409)["code"] == "SAMPLE_REVIEWER"
    assert (
        send(desk, "label", role="risk", sid=sid, revision=1, truth=TRUTH, status=409)["code"]
        == "SAMPLE_STALE"
    )
    other = dict(TRUTH, product="PEAR")
    send(desk, "label", role="risk", sid=sid, revision=2, truth=other)
    assert fetch(desk, sid)["item"]["state"] == "CONFLICT"
    assert (
        send(desk, "resolve", role="risk", sid=sid, revision=3, choice=0, status=403)["code"]
        == "SAMPLE_DENIED"
    )
    send(desk, "resolve", sid=sid, revision=3, choice=1)
    assert fetch(desk, sid)["item"]["truth"] == other
    send(desk, "withdraw", sid=sid, revision=4, confirm=True)
    result = fetch(desk, sid)["item"]
    assert result["state"] == "WITHDRAWN" and not result["votes"] and not result["truth"]
    assert "image" not in result and "photo" not in result and len(result["history"]) == 5
    assert send(desk, "add", status=409, **b)["code"] == "SAMPLE_WITHDRAWN"


@pytest.mark.parametrize("role", ["service", "shipping", "returns", "ops"])
def test_roles(desk, role):
    fetch(desk, role=role, status=403)
    send(desk, "seed", role, status=403)


@pytest.mark.parametrize("op", ["add", "seed", "resolve", "evaluate", "withdraw"])
def test_risk_boundary(desk, op):
    assert send(desk, op, "risk", 403)["code"] == "SAMPLE_DENIED"


@pytest.mark.parametrize(
    "change",
    [
        dict(masked=False),
        dict(consent=False),
        dict(cloud=1),
        dict(stage="xxx"),
        dict(cohort="actual-name"),
        dict(cohort="LOT-FF00000003"),
        dict(kind="REAL"),
        dict(permit="123"),
        dict(kind="REAL", permit="tel:100"),
        dict(url="https://example.org/"),
        dict(filename="no"),
        dict(order="no"),
        dict(fingerprint="bad"),
        dict(model="other"),
        dict(kind="SIM"),
        dict(masked=1),
        dict(cohort=None),
        dict(extra=""),
    ],
)
def test_new_fields(desk, change):
    send(desk, "add", status=422, **upload(11, **change))


@pytest.mark.parametrize(
    "q",
    [
        dict(kind="ALL"),
        dict(stage="RETURNING"),
        dict(page=0),
        dict(page="1.0"),
        dict(state="CLOSED"),
        dict(sid=".."),
        dict(split="test"),
        dict(user="test"),
    ],
)
def test_query(desk, q):
    fetch(desk, status=422, **q)


def test_digest(desk):
    assert send(desk, "add", status=409, **upload(20, fingerprint="f" * 64))["code"] == "SAMPLE_PREVIEW"
    b = upload(20)
    r = desk.c["manage"].post("/samples/actions", json=dict(b, action="add", command_id=str(uuid4())))
    assert r.status_code == 422
    assert desk.c["risk"].post("/samples/preview", json=b["region"]).status_code == 403


def test_concurrent(desk):
    b = upload(27)

    def post(_):
        key = str(uuid4())
        return (
            desk.c["manage"]
            .post(
                "/samples/actions",
                json=dict(b, action="add", command_id=key),
                headers={"Idempotency-Key": key},
            )
            .status_code
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(post, range(2))) == [200, 409]


def test_batches(desk):
    ids = [add(desk, n, stage="SERVICE", cohort="LOT-00000002AA") for n in (32, 60)]
    assert len({fetch(desk, s)["item"]["partition_name"] for s in ids}) == 1
    assert (
        send(
            desk,
            "add",
            status=409,
            **upload(64, kind="REAL", permit="AUTH-0000000111", cohort="LOT-00000002AA"),
        )["code"]
        == "SAMPLE_COHORT"
    )
    assert fetch(desk, stage="SERVICE", state="OPEN")["total"] >= 2
    assert fetch(desk, kind="REAL")["total"] == 0


def test_no_send(desk):
    assert send(desk, "evaluate", status=403, **ready(desk, 75, False))["code"] == "SAMPLE_CONSENT"
    assert send(desk, "evaluate", status=409, **ready(desk, 84, True))["code"] == "AI_DISABLED"


@pytest.fixture
def cloud(desk, monkeypatch, tmp_path):
    monkeypatch.setenv("SHIP_AI_CLOUD", "1")
    monkeypatch.setenv("SHIP_AI_DAILY", "4")
    monkeypatch.setattr(model, "_CREDENTIALS", ("unused", "stub"))
    monkeypatch.setattr(desk.repo, "meter", Ledger(tmp_path), raising=False)
    monkeypatch.setattr(desk.repo, "site", object(), raising=False)
    calls = []

    def fixture(images):
        calls.extend(images)
        return dict(frames=[dict(FRAME, code="123456789")], tokens=320, usage=USAGE, elapsed_ms=15)

    monkeypatch.setattr(model, "cloud", fixture)
    return calls


def test_evaluate(desk, cloud, monkeypatch):
    b = ready(desk, 90, True)
    send(desk, "evaluate", status=403, **dict(b, confirm=False))
    send(desk, "evaluate", status=403, **dict(b, fingerprint="0" * 64))
    key = str(uuid4())
    send(desk, "evaluate", status=202, cmd=key, **b)
    item = finish(desk, b["sid"])
    assert send(desk, "evaluate", cmd=key, **b)["replayed"]
    assert cloud == [base64.b64decode(item["image"])]
    result = item["result"]
    assert result["status"] == "DONE" and not result["passed"] and not result["scores"]["code"]
    assert "123456789" not in str(result) and result["tokens"] == 320
    assert desk.repo.meter.summary()["quality_calls"] == 1
    assert sum(r["evaluated"] for r in fetch(desk)["stats"]) == 1
    send(desk, "evaluate", status=409, **dict(b, revision=item["revision"]))
    monkeypatch.setattr(model, "PROMPT", "new")
    assert fetch(desk, b["sid"])["item"]["result"] == {"status": "OUTDATED"}
    assert sum(r["evaluated"] for r in fetch(desk)["stats"]) == 0


def test_during_withdraw(desk, cloud, monkeypatch):
    b = ready(desk, 104, True)
    notify = Event()
    release = Event()
    old = model.cloud

    def pause(images):
        notify.set()
        assert release.wait(10)
        return old(images)

    monkeypatch.setattr(model, "cloud", pause)
    send(desk, "evaluate", status=202, **b)
    try:
        assert notify.wait(10)
        send(desk, "withdraw", sid=b["sid"], revision=4, confirm=True)
    finally:
        release.set()
    until = time.monotonic() + 10
    while sample_api.RUNNING and time.monotonic() < until:
        time.sleep(0.1)
    assert not sample_api.RUNNING
    item = fetch(desk, b["sid"])["item"]
    assert item["result"] is None and "image" not in item


def test_failed_no_retry(desk, cloud, monkeypatch):
    b = ready(desk, 112, True)

    def broken(images):
        cloud.append(1)
        raise model.ProviderError("UNAVAILABLE")

    monkeypatch.setattr(model, "cloud", broken)
    send(desk, "evaluate", status=202, **b)
    assert finish(desk, b["sid"])["result"]["status"] == "FAILED"
    assert cloud == [1]


def test_restore(desk, tmp_path):
    sid = add(desk, 120)
    before = fetch(desk, sid)["item"]
    with desk.repo.env.freeze:
        output = persist_pg.dump(desk.repo.env.owner, tmp_path / "copy")
    assert output["samples"]["sample_item"] >= 1
    send(desk, "withdraw", sid=sid, revision=1, confirm=True)
    with temporary() as owner:
        persist_pg.migrate(owner)
        assert persist_pg.restore(owner, tmp_path / "copy") == output
        with psycopg.connect(owner) as c:
            assert sample_store.get(c, sid)["photo"] == base64.b64decode(before["image"])
            sample_api.purge(c, desk.repo)
            assert sample_store.get(c, sid)["photo"] is None
            sample_store.reconcile(c)


@pytest.mark.parametrize(
    "column,expected",
    [
        ("photo='x'::bytea", "SAMPLE_MEDIA"),
        ("permit='bad'", "SAMPLE_RECONCILE"),
        ("revision=17", "SAMPLE_RECONCILE"),
    ],
)
def test_integrity(desk, column, expected):
    sid = add(desk, {"SAMPLE_MEDIA": 130}.get(expected, 132 if "permit" in column else 134))
    with psycopg.connect(desk.repo.env.owner) as c:
        c.execute("update ship_samples.sample_item set " + column + " where sid=%s", (sid,))
        with pytest.raises(RuntimeError, match=expected):
            sample_store.reconcile(c)
        c.rollback()


@pytest.mark.parametrize(
    "fields",
    [
        dict(count=0),
        dict(count=1000),
        dict(count=True),
        dict(count=2.3),
        dict(quality="DARK"),
        dict(quality="GLARE"),
        dict(product="UNKNOWN"),
        dict(mark="FOREIGN"),
        dict(zone="MC"),
        dict(mark="MOLD"),
        dict(product="pear"),
        dict(package="OK"),
        dict(quality="HEALTHY"),
        dict(code="x"),
        dict(quality=None),
        dict(slot=0),
    ],
)
def test_bad_labels(fields):
    with pytest.raises(Problem):
        rules.ref(dict(TRUTH, **fields))


@pytest.mark.parametrize(
    "change",
    [
        dict(crop=[0, 0, 0, 10]),
        dict(crop=[1, 2, 100, 6]),
        dict(crop=[-1, 2, 33, 66]),
        dict(crop=[0, 0, True, 30]),
        dict(crop=[0, 0, 10, 10]),
        dict(masks=[AREA] * 13),
        dict(masks=[1, 2]),
        dict(image=""),
        dict(image="#####"),
        dict(image="AAAA"),
    ],
)
def test_bad_pictures(change):
    with pytest.raises(Problem):
        rules.sanitize(dict(picture(100), **change))


def test_strip_mask():
    raw = rules.sanitize(dict(picture(12), masks=[[0, 0, 30, 100]], crop=[0, 0, 80, 80]))
    assert b"NO-SOURCE-METADATA" not in raw
    with Image.open(io.BytesIO(raw)) as im:
        assert im.size == (240, 176) and max(im.getpixel((30, 25))) < 6 and im.getpixel((200, 30))[1] > 120


@pytest.mark.parametrize(
    "level,expected",
    [(0, "DARK"), (22, "DARK"), (109, "CLEAR"), (206, "CLEAR"), (231, "GLARE"), (255, "GLARE")],
)
def test_guard(level, expected):
    out = io.BytesIO()
    Image.new("L", (176, 144), level).save(out, "JPEG")
    raw = dict(frames=[dict(FRAME)], tokens=123)
    reviewed = model.for_review(raw, [out.getvalue()])
    frame = reviewed["frames"][0]
    assert reviewed["tokens"] == 123 and raw["frames"][0] == FRAME
    assert frame is not raw["frames"][0]
    assert frame["quality"] == expected
    if expected != "CLEAR":
        assert frame["product"] == "UNKNOWN" and frame["count"] is None


@pytest.mark.parametrize("index", range(12))
def test_grading(index):
    case, image = rules.challenges()[index]
    truth = case["truth"]
    assert rules.classify(truth, dict(FRAME, **truth))["passed"] and image.startswith(b"\xff\xd8")
    assert not rules.classify(truth, dict(FRAME, **truth, code="123456"))["passed"]


def test_flags():
    assert rules.classify(TRUTH, dict(FRAME, mark="GREEN_PATCH", zone="TR"))["false_alarm"]
    assert rules.classify(dict(TRUTH, mark="FOREIGN", zone="MC"), FRAME)["miss"]
    assert rules.classify(TRUTH, dict(FRAME, confidence="LOW"))["abstained"]
    assert set(rules.split(f"LOT-{i:010X}") for i in range(80)) == {"DEV", "TEST"}


def test_offline():
    data = special_accept.run()
    assert data["status"] == "OFFLINE" and not data["field_approved"] and data["total"] == 12


@pytest.mark.parametrize("index", [0, 1, 5, 8, 11])
def test_demo_is_not_real(index):
    _, image = rules.challenges()[index]
    with pytest.raises(Problem, match="SAMPLE_SYNTHETIC"):
        rules.reject_fixture(dict(image=base64.b64encode(image).decode()))


def test_ungradable():
    with pytest.raises(Problem, match="SAMPLE_UNCERTAIN"):
        rules.ref(dict.fromkeys(rules.FIELDS, "UNKNOWN") | dict(count=None))


def test_hold_keeps_right_to_withdraw(desk, cloud, monkeypatch):
    b = ready(desk, 152, True)
    monkeypatch.setattr(sample_api.advice_api, "allowed", lambda repo: False)
    assert not fetch(desk)["online"]
    assert send(desk, "evaluate", status=409, **b)["code"] == "AI_HOLD"
    send(desk, "withdraw", sid=b["sid"], revision=3, confirm=True)
    assert "image" not in fetch(desk, b["sid"])["item"]
    assert not cloud


def test_limit(desk, cloud, monkeypatch):
    b = ready(desk, 162, True)
    monkeypatch.setenv("SHIP_AI_DAILY", "1")
    desk.repo.meter.book("used", 1)
    desk.repo.meter.finish("used", USAGE, True)
    assert send(desk, "evaluate", status=429, **b)["code"] == "AI_BUDGET"
    assert not cloud


def test_interrupted():
    item = dict(result=dict(status="RUNNING", job="qa:sample:no-thread", prompt=model.PROMPT))
    assert sample_api.live_result(item)["status"] == "INTERRUPTED"


def test_cloud_isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(model, "_CREDENTIALS", ("unused", "stub"))
    monkeypatch.setenv("SHIP_AI_CLOUD", "1")
    monkeypatch.setenv("SHIP_AI_DAILY", "10")
    calls = []
    reference = rules.challenges()

    def mock(pictures):
        assert len(pictures) == 4
        offset = len(calls) * 4
        answers = []
        for i, pic in enumerate(pictures):
            case, expected = reference[offset + i]
            assert expected == pic
            answers.append(dict(FRAME, **case["truth"]) | {"slot": i + 1})
        calls.append(1)
        return dict(frames=answers, usage=USAGE, tokens=320)

    monkeypatch.setattr(model, "cloud", mock)
    ledger = Ledger(tmp_path)
    result = special_accept.run(ledger, "simulated-special")
    assert result["status"] == "PASS" and result["passed"] == 12 and ledger.summary()["today"] == 3
    with pytest.raises(Problem, match="AI_CONFLICT"):
        special_accept.run(ledger, "simulated-special")
    assert len(calls) == 3


@pytest.mark.parametrize("enabled", [False, True])
def test_entry(monkeypatch, enabled):
    from pilot import delivery_wizard as w

    calls = []
    monkeypatch.setattr(w.webbrowser, "open_new_tab", lambda url: calls.append(url) or enabled)

    class Dialog:
        def notice(self, *a):
            calls.append(a)

    w.Wizard.open_remote(Dialog())
    assert calls[0] == "https://api.hazelsight.work/"
    assert len(calls) == (1 if enabled else 2)

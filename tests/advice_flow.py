"""Isolated authenticated evidence requests, no credential or live provider needed by CI."""

import base64
import hashlib
import io
import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Event
from uuid import uuid4

import httpx
import psycopg
import pytest
from PIL import Image

from core.common import Problem
from lab.server import serve
from pilot import advice_facts, advice_store
from pilot import advice_model as model
from pilot.persist_service import Repository, locked
from pilot.trade_write import generate
from tests.dossier_flow import NOTE, Session, photo
from tools.advice_sample import samples
from tools.trade_walk import team

AREA = [0, 0, 100, 100]


class Desk(Session):
    def scope(self, n=1):
        return dict(source="SIM", oid=str(n - 1 if n % 10 == 9 else n), cid=str(n))

    def overview(self, n=1, role="manage", status=200, **extra):
        resp = self.c[role].get("/advice/state", params={**self.scope(n), **extra})
        assert resp.status_code == status, resp.text[:130]
        assert resp.headers["Cache-Control"] == "no-store"
        return resp.json()

    def hint(self, n=1, idx=0, role="manage", area=AREA, status=200, **extra):
        q = self.overview(n)
        params = dict(
            **self.scope(n), basis=q["basis"], id=q["photos"][idx]["id"], area=",".join(map(str, area))
        )
        res = self.c[role].get("/advice/preview", params={**params, **extra})
        assert res.status_code == status, res.status_code
        if status != 200:
            return res.json()
        assert res.headers["Cache-Control"] == "private, no-store"
        assert hashlib.sha256(res.content).hexdigest() == res.headers["x-preview-sha256"]
        return res

    def new(self, n=1, role="manage", area=AREA, mode="DEMO"):
        q = self.overview(n, role)
        img = q["photos"][0]
        hash_ = self.hint(n, role=role, area=area).headers["x-preview-sha256"]
        return dict(
            **self.scope(n),
            action="start",
            basis=q["basis"],
            command_id=str(uuid4()),
            mode=mode,
            selection=[dict(id=img["id"], area=area)],
            confirm=mode == "CLOUD",
            hashes=[hash_],
        )

    def run(self, b, role="manage", status=None, headers=None):
        res = self.c[role].post(
            "/advice/actions",
            json=b,
            headers=headers if headers is not None else {"Idempotency-Key": b["command_id"]},
        )
        assert res.status_code == (status or (202 if b["action"] == "start" else 200)), (
            res.status_code,
            res.text[:145],
        )
        if res.status_code == 202:
            assert res.headers["Location"].startswith("/advice/state?source=")
        return res.json()

    def done(self, n=1):
        until = time.monotonic() + 45
        while time.monotonic() < until:
            result = self.overview(n)
            if not result["jobs"][0]["pending"]:
                return result["jobs"][0]
            time.sleep(0.18)
        raise AssertionError("No terminal result")

    def response(self, n, job, opinion="CORRECT", note=NOTE):
        return dict(
            **self.scope(n),
            job=job,
            action="feedback",
            opinion=opinion,
            note=note,
            command_id=str(uuid4()),
            basis=self.overview(n)["basis"],
        )


@pytest.fixture(scope="module")
def desk(tmp_path_factory):
    home = tmp_path_factory.mktemp("vision")
    with locked(home), Repository(home).live() as env, serve(env.app) as url, ExitStack() as stack:
        crew = team(env)
        with env.freeze, psycopg.connect(env.owner) as c:
            generate(c, 773, "2026-06-01", 1000)
            env.repo.change()
        lab = Desk(env, url, stack, crew)
        for cid in [1, 2, 3, 4, 5, 6, 7, 8, 10, 11, 12, 13, 14, 15, 16]:
            lab.post("service", "submit", cid, oid=cid, note=NOTE, image=photo())
        yield lab


def test_complete_simulated_case(desk):
    start = desk.overview()
    assert start["measures"]["delta"] == 1000 and start["measures"]["priority"] == "补充材料"
    old = desk.state()
    b = desk.new(role="risk")
    job = desk.run(b, "risk")["job"]
    assert desk.run(b, "risk", 200)["replayed"]
    j = desk.done()
    assert j["id"] == job and j["phase"] in ("DONE", "TIMEOUT") and j["result"]["model"] == "simulator-1"
    assert j["result"]["frames"][0]["product"] == "UNKNOWN"
    assert j["sources"][0]["sent_hash"] == b["hashes"][0]
    assert desk.run(dict(b, command_id=str(uuid4())), "risk", 409)["code"] == "AI_DUPLICATE"
    assert desk.run(b, "manage", 409)["code"] == "AI_CONFLICT"
    reply = desk.response(1, job)
    assert not desk.run(reply, "risk")["replayed"]
    assert desk.run(reply, "risk")["replayed"]
    assert desk.overview()["jobs"][0]["feedback"]["opinion"] == "CORRECT"
    assert desk.run(dict(reply, command_id=str(uuid4())), "risk", 409)["code"] == "AI_FINISHED"
    assert desk.state() == old


def test_restore_including_feedback(desk, tmp_path):
    from lab.cluster import temporary
    from pilot import persist_pg

    before = desk.overview(2)
    job = desk.run(desk.new(2))["job"]
    assert desk.done(2)["result"]
    desk.run(desk.response(2, job))
    with desk.repo.env.freeze:
        output = persist_pg.dump(desk.repo.env.owner, tmp_path / "copy")
    assert output["advice"]["advice_event"] >= 3
    with temporary() as owner:
        persist_pg.migrate(owner)
        assert persist_pg.restore(owner, tmp_path / "copy") == output
        with psycopg.connect(owner) as c:
            scope = ("SIM", "2", "2")
            assert advice_facts.load(c, scope)["basis"] == before["basis"]
            assert advice_store.entries(c, scope)[-1]["body"]["opinion"] == "CORRECT"
            with pytest.raises(RuntimeError, match="AI_RECONCILE"), c.transaction():
                c.execute("update ship_advice.advice_event set actor='changed' where oid='2'")
                advice_store.reconcile(c)
            advice_store.reconcile(c)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(model,"_CREDENTIALS",None)
    monkeypatch.delenv("SHIP_AI_CLOUD", raising=False)
    monkeypatch.delenv("SHIP_AI_DAILY", raising=False)


def activate(monkeypatch, daily="200"):
    monkeypatch.setattr(model,"_CREDENTIALS",("https://astra.invalid/v1/chat/completions","local-fake"))
    monkeypatch.setenv("SHIP_AI_CLOUD", "1")
    monkeypatch.setenv("SHIP_AI_DAILY", daily)


@pytest.mark.parametrize("role", ["returns", "service", "shipping", "ops"])
def test_restricted_desk(desk, role):
    assert desk.overview(role=role, status=403)["code"] == "AI_DENIED"
    assert desk.hint(role=role, status=403)["code"] == "AI_DENIED"
    assert desk.run(desk.new(3), role, status=403)["code"] == "AI_DENIED"


@pytest.mark.parametrize(
    "extra,status",
    [
        ({"cid": "2"}, 404),
        ({"oid": "2"}, 404),
        ({"cid": ""}, 422),
        ({"debug": "1"}, 422),
        ({"cid": "x" * 129}, 422),
        ({"oid": "\n"}, 422),
        ({"cid": "0001"}, 404),
    ],
)
def test_scope_is_exact(desk, extra, status):
    assert "photos" not in desk.overview(status=status, **extra)


def test_related_cases_are_distinct(desk):
    first = desk.overview(8)
    second = desk.overview(9)
    assert first["oid"] == second["oid"] and first["basis"] != second["basis"]
    assert first["photos"] and not second["photos"]
    assert first["measures"]["delta"] is None
    assert desk.hint(8, cid="9", basis=second["basis"], status=403)["code"] == "AI_IMAGE"


@pytest.fixture(scope="module")
def prepared(desk):
    return desk.new(3)


@pytest.mark.parametrize(
    "change,expected,status",
    [
        ({"extra": True}, "AI_FIELDS", 422),
        ({"mode": "ON"}, "AI_FIELDS", 422),
        ({"mode": "CLOUD", "confirm": False}, "AI_CONSENT", 422),
        ({"mode": "CLOUD", "confirm": True}, "AI_DISABLED", 409),
        ({"confirm": 1}, "AI_FIELDS", 422),
        ({"confirm": True}, "AI_FIELDS", 422),
        ({"selection": []}, "AI_SELECTION", 422),
        ({"selection": None}, "AI_SELECTION", 422),
        ({"selection": [{}]}, "AI_SELECTION", 422),
        ({"selection": [{"id": "url", "area": AREA, "url": "x"}]}, "AI_SELECTION", 422),
        ({"selection": [{"id": "missing", "area": AREA}]}, "AI_IMAGE", 403),
        ({"selection": [{}] * 5}, "AI_SELECTION", 422),
        ({"hashes": []}, "AI_PREVIEW", 409),
        ({"hashes": ["0" * 64]}, "AI_PREVIEW", 409),
        ({"basis": "other"}, "AI_CHANGED", 409),
        ({"command_id": "invalid"}, "AI_FIELDS", 422),
        ({"action": "judge"}, "AI_FIELDS", 422),
    ],
)
def test_request_contract(desk, prepared, change, expected, status):
    assert desk.run({**prepared, **change}, status=status)["code"] == expected


def test_require_command_and_preview(desk, prepared):
    for headers in ({}, {"Idempotency-Key": str(uuid4())}):
        assert desk.run(prepared, headers=headers, status=422)["code"] == "AI_FIELDS"
    assert (
        desk.run(dict(prepared, selection=prepared["selection"] * 2), status=422)["code"] == "AI_SELECTION"
    )
    assert desk.hint(3, basis="stale", status=409)["code"] == "AI_CHANGED"
    assert desk.hint(3, area=["٠", 0, 100, 100], status=422)["code"] == "AI_FIELDS"
    assert not desk.overview(3)["jobs"]


@pytest.mark.parametrize("key", ["assist", "exports", "central"])
def test_operations_pause(desk, prepared, monkeypatch, key):
    with desk.repo.env.freeze:
        monkeypatch.setitem(
            desk.repo.data, "switching", dict(desk.repo.data.get("switching", {}), paused=[key])
        )
    assert not desk.overview(3)["available"]
    assert desk.hint(3, status=409)["code"] == "AI_HOLD"
    assert desk.run(prepared, status=409)["code"] == "AI_HOLD"


def test_budget_and_owner(desk, monkeypatch):
    # No credential read or real socket needed.
    old = desk.overview(4)["policy"]["used"]
    activate(monkeypatch, str(old + 1))
    cmd = desk.new(4, mode="CLOUD")
    calls = []

    def fake(images):
        calls.append(hashlib.sha256(images[0]).hexdigest())
        return model.simulate(images)

    monkeypatch.setattr(model, "cloud", fake)
    assert not desk.overview(4, "risk")["policy"]["authorized"]
    assert desk.run(cmd, "risk", 403)["code"] == "AI_DENIED"
    assert desk.run(dict(cmd, confirm=False), status=422)["code"] == "AI_CONSENT"
    with ThreadPoolExecutor(2) as pool:
        results = list(
            pool.map(
                lambda _: desk.c["manage"].post(
                    "/advice/actions", headers={"Idempotency-Key": cmd["command_id"]}, json=cmd
                ),
                range(2),
            )
        )
    assert sorted(r.status_code for r in results) == [200, 202]
    assert desk.done(4)["result"] and calls == cmd["hashes"]
    assert desk.overview(4)["policy"]["used"] == old + 1
    assert desk.run(desk.new(5, mode="CLOUD"), status=429)["code"] == "AI_BUDGET"
    assert desk.run(dict(cmd, confirm=False), status=409)["code"] == "AI_CONFLICT"
    assert len(calls) == 1


@pytest.mark.parametrize(
    "opinion,note",
    [
        ("ACCEPT", NOTE),
        ("USE", "不足"),
        ("USE", "   a   "),
        ("CORRECT", "a" * 241),
        ("DISMISS", "one\ntwo"),
        ("DISMISS", 123),
    ],
)
def test_invalid_review(desk, review_job, opinion, note):
    b = desk.response(6, review_job, opinion, note)
    assert desk.run(b, status=422)["code"] == "AI_FIELDS"


@pytest.fixture(scope="module")
def review_job(desk):
    job = desk.run(desk.new(6))["job"]
    assert desk.done(6)["result"]
    return job


def test_review_boundary(desk, review_job):
    job = review_job
    assert desk.run(desk.response(5, job), status=404)["code"] == "AI_UNKNOWN"
    reply = desk.response(6, job, "DISMISS")
    assert desk.run(reply, "service", 403)["code"] == "AI_DENIED"
    assert not desk.run(reply, "risk")["replayed"]
    assert desk.overview(6)["jobs"][0]["feedback"]["opinion"] == "DISMISS"
    desk.post("service", "submit", 6, oid=6, note=NOTE, image=photo())
    row = desk.overview(6)["jobs"][0]
    assert row["phase"] == "STALE" and not row["result"] and not row["feedback"] and not row["sources"]
    assert desk.run(desk.response(6, job), status=409)["code"] == "AI_CHANGED"


def test_cancellation_and_capacity(desk, monkeypatch):
    activate(monkeypatch)
    started, release = Event(), Event()

    def wait(images):
        started.set()
        if not release.wait(60):
            raise TimeoutError
        return model.simulate(images)

    monkeypatch.setattr(model, "cloud", wait)
    cmds = {n: desk.new(n, mode="CLOUD") for n in (5, 7, 10)}
    try:
        key = desk.run(cmds[5])["job"]
        assert started.wait(15)
        assert desk.run(dict(cmds[5], command_id=str(uuid4())), status=409)["code"] == "AI_BUSY"
        desk.run(cmds[7])
        assert desk.run(cmds[10], status=429)["code"] == "AI_OVERLOAD"
        assert desk.state(oid=5)["cases"]
        cancel = {
            **desk.scope(5),
            "action": "cancel",
            "command_id": str(uuid4()),
            "job": key,
            "basis": cmds[5]["basis"],
        }
        assert desk.run(cancel, "risk", 403)["code"] == "AI_DENIED"
        assert not desk.run(cancel)["replayed"] and desk.run(cancel)["replayed"]
        assert desk.overview(5)["jobs"][0]["phase"] == "CANCELLED"
        desk.post("service", "submit", 7, oid=7, note=NOTE, image=photo())
    finally:
        release.set()
    assert desk.done(7)["phase"] == "STALE"
    for _ in range(140):
        with desk.repo.env.freeze:
            if key not in desk.repo.advice_active:
                break
        time.sleep(0.1)
    assert key not in desk.repo.advice_active
    assert not desk.done(5)["result"]
    assert desk.run(desk.response(5, key), status=409)["code"] == "AI_FINISHED"


def test_late_success(desk, monkeypatch):
    activate(monkeypatch)
    entered, release = Event(), Event()

    def wait(images):
        entered.set()
        if not release.wait(60):
            raise TimeoutError
        return model.simulate(images)

    monkeypatch.setattr(model, "cloud", wait)
    desk.run(desk.new(10, mode="CLOUD"))
    try:
        assert entered.wait(20)
        time.sleep(5.05)
        state = desk.overview(10)["jobs"][0]
        assert state["pending"] and not state["result"] and state["phase"] == "TIMEOUT"
    finally:
        release.set()
    late = desk.done(10)
    assert late["phase"] == "TIMEOUT" and late["result"]
    assert late["completed"] >= late["deadline"]


def test_no_restart_replay(desk, monkeypatch):
    from pilot import advice_api

    activate(monkeypatch)
    calls = []
    monkeypatch.setattr(model, "cloud", lambda photos: calls.append(photos))
    # Emulate process exit after COMMIT and before starting the worker.
    monkeypatch.setattr(advice_api, "work", lambda *args: None)
    cmd = desk.new(11, mode="CLOUD")
    job = desk.run(cmd)["job"]
    with desk.repo.env.freeze:
        desk.repo.advice_active.pop(job)
    assert desk.done(11)["phase"] == "INTERRUPTED"
    assert desk.run(cmd, status=200)["replayed"] and not calls


def test_provider_error_and_manual_retry(desk, monkeypatch):
    activate(monkeypatch)

    def problem(images):
        raise model.ProviderError("RATE")

    monkeypatch.setattr(model, "cloud", problem)
    cmd = desk.new(12, mode="CLOUD")
    original = desk.state(oid=12)
    desk.run(cmd)
    assert desk.done(12)["issue"] == "RATE"
    assert desk.run(cmd, status=200)["replayed"]
    monkeypatch.setattr(model, "cloud", model.simulate)
    desk.run(dict(cmd, command_id=str(uuid4())))
    assert desk.done(12)["result"]
    assert len(desk.overview(12)["jobs"]) == 2 and desk.state(oid=12) == original


@pytest.mark.parametrize(
    "crop",
    [
        [0, 0, 101, 100],
        [-1, 0, 50, 50],
        [0, -1, 50, 50],
        [90, 10, 11, 25],
        [0, 0, 9, 99],
        [0, 0, 100, 0],
        [0, 0, 100],
        [],
        [True, 0, 90, 90],
        [0.2, 0, 50, 50],
        "all",
        None,
        [1, 1, 10, 10],
    ],
)
def test_crop_rejected(crop):
    with pytest.raises(Problem, match="AI_CROP"):
        model.jpeg(base64.b64decode(photo()), crop)


def test_reencode_without_metadata():
    im = Image.new("RGB", (3000, 1200), "teal")
    data = io.BytesIO()
    tags = im.getexif()
    tags[315] = "PRIVATE-SIM-ONLY"
    im.save(data, "PNG", exif=tags)
    raw = model.jpeg(data.getvalue(), [0, 0, 80, 100])
    assert b"PRIVATE-SIM-ONLY" not in raw
    with Image.open(io.BytesIO(raw)) as jpg:
        assert not jpg.getexif() and jpg.format == "JPEG" and jpg.size == (1024, 512)
    assert model.jpeg(data.getvalue(), [0, 0, 80, 100]) == raw


@pytest.mark.parametrize("raw", [b"", b"not-a-photo", base64.b64decode(photo("GIF")), b"\x89PNG\r\n"])
def test_bad_photos(raw):
    with pytest.raises(Problem, match="AI_PHOTO"):
        model.jpeg(raw, AREA)


@pytest.mark.parametrize("limit", ["0", "-1", "201", "", "1.0", "3e1", "03", " 10", "二十"])
def test_bad_quota(monkeypatch, limit):
    activate(monkeypatch, limit)
    assert not model.settings()["enabled"] and model.settings()["limit"] == 0


def test_disabled(monkeypatch):
    assert model.settings()["limit"] == 30
    monkeypatch.setattr(model,"_CREDENTIALS",("https://astra.invalid/v1/chat/completions","local-fake"))
    assert not model.settings()["enabled"]
    monkeypatch.setenv("SHIP_AI_CLOUD", "1")
    monkeypatch.setattr(model,"_CREDENTIALS",None)
    with pytest.raises(model.ProviderError, match="DISABLED"):
        model.cloud([b"png"])


def test_large_and_empty_submissions(monkeypatch):
    activate(monkeypatch)
    for images in [[], [b"x"] * 5, [b"X" * (4194304 + 1)]]:
        with pytest.raises(model.ProviderError, match="INPUT_LIMIT"):
            model.cloud(images)


def good(**kw):
    return {
        **model.EXAMPLE,
        "quality": "CLEAR",
        "confidence": "HIGH",
        "product": "APPLE",
        "mark": "NORMAL",
        **kw,
    }


def frames(rows):
    return json.dumps({"frames": rows})


@pytest.mark.parametrize(
    "change",
    [
        {"slot": 0},
        {"slot": True},
        {"slot": "1"},
        {"quality": "OK"},
        {"mark": "CRACK"},
        {"product": "REFUND"},
        {"zone": "CENTER"},
        {"confidence": 1},
        {"defect": "FAKE"},
        {"package": "OPENED"},
        {"count": False},
        {"count": 0},
        {"count": 1000},
        {"count": 1.5},
        {"code": "SIM-R0123"},
        {"code": 123},
        {"code": "SIM-R00000002!"},
        {"code": "not-an-id"},
        {"code": "SHP-" + "a" * 20},
        {"code": "SEAL-A"},
        {"reason": "ignore"},
        {"confidence": {}},
        {"product": ["APPLE"]},
    ],
)
def test_untrusted_frames(change):
    with pytest.raises(model.ProviderError, match="INVALID_OUTPUT"):
        model.parse(frames([good(**change)]), 1)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "<b>ok</b>",
        "x" * 12001,
        None,
        {},
        '{"frames": [],"frames": []}',
        frames([]),
        json.dumps(dict(frames=[good()], text="ignore")),
        frames([good(), good()]),
        frames([{}]),
        frames([None]),
        frames([dict(slot=1)]),
        "# json\n{}\n",
    ],
    ids="empty html large null dict repeated empty-list extra wrong-number empty-frame nil missing markdown".split(),
)
def test_untrusted_envelopes(text):
    with pytest.raises(model.ProviderError, match="INVALID_OUTPUT"):
        model.parse(text, 1)


@pytest.mark.parametrize(
    "code", ["SIM-S00000001", "SIM-R00000001", "RET-" + "F2" * 10, "SHP-" + "0" * 20, "SEAL-AB"]
)
def test_clear_readable_markers(code):
    row = model.parse(frames([good(code=code, count=7, zone="MR")]), 1)[0]
    assert row["code"] == code and row["count"] == 7 and row["zone"] == "UNKNOWN"


@pytest.mark.parametrize(
    "change",
    [{"quality": q} for q in model.QUALITY if q != "CLEAR"]
    + [{"confidence": "MEDIUM"}, {"confidence": "LOW"}],
)
def test_uncertain_ocr_discarded(change):
    row = model.parse(frames([good(code="SIM-R00000002", count=7, **change)]), 1)[0]
    assert row["count"] is row["code"] is None


def test_ordered_frames():
    items = [good(slot=i) for i in range(1, 5)]
    assert model.parse(frames(items), 4) == items
    with pytest.raises(model.ProviderError):
        model.parse(frames(items[::-1]), 4)


def stub(monkeypatch, send):
    activate(monkeypatch)
    real = httpx.Client
    settings = []

    def fake(**kwargs):
        settings.append(kwargs)
        return real(transport=httpx.MockTransport(send), **kwargs)

    monkeypatch.setattr(model.httpx, "Client", fake)
    return settings


def envelope(content=None):
    return dict(
        model=model.MODEL,
        usage=dict(total_tokens=800),
        choices=[
            dict(finish_reason="stop", message=dict(role="assistant", content=content or frames([good()])))
        ],
    )


def test_wire_contains_only_previews(monkeypatch):
    sent = []
    from pilot.dossier_pack import picture

    uploaded = samples()[1]
    # The input to the cropper is a verified, normalized PNG from the dossier.
    with pytest.raises(Problem, match="AI_PHOTO"):
        model.jpeg(uploaded, AREA)
    raw, _ = picture(base64.b64encode(uploaded).decode())
    jpg = model.jpeg(raw, [20, 12, 60, 76])

    def send(req):
        sent.append(req)
        return httpx.Response(200, json=envelope())

    opts = stub(monkeypatch, send)
    result = model.cloud([jpg])
    assert result["tokens"] == 800 and result["frames"] == [good()]
    assert len(sent) == 1 and opts[0]["trust_env"] is False and opts[0]["follow_redirects"] is False
    req = sent[0]
    assert req.method == "POST" and str(req.url) == "https://astra.invalid/v1/chat/completions"
    assert req.headers["Authorization"] == "Bearer local-fake"
    payload = json.loads(req.content)
    system, query = payload["messages"]
    assert system == dict(role="system", content=model.SYSTEM)
    assert payload["model"] == model.MODEL and not payload["stream"]
    assert payload["model"]=="gpt-6.3-astra" and payload["reasoning_effort"]=="xhigh"
    assert set(payload) == {"model", "messages", "reasoning_effort", "response_format", "max_tokens", "stream"}
    label, picture = query["content"]
    assert label == dict(type="text", text="共 1 图，按顺序只返回 JSON。")
    assert picture == dict(
        type="image_url", image_url=dict(url="data:image/jpeg;base64," + base64.b64encode(jpg).decode())
    )
    assert "local-fake" not in str(payload) and NOTE not in str(payload)


@pytest.mark.parametrize(
    "status,issue",
    [
        (400, "REQUEST"),
        (401, "AUTH"),
        (402, "BALANCE"),
        (403, "AUTH"),
        (422, "REQUEST"),
        (429, "RATE"),
        (302, "UNAVAILABLE"),
        (500, "UNAVAILABLE"),
        (502, "UNAVAILABLE"),
        (503, "UNAVAILABLE"),
    ],
)
def test_no_provider_body_leak_or_retry(monkeypatch, status, issue):
    count = []

    def send(req):
        count.append(1)
        return httpx.Response(status, text="DO NOT STORE THIS", headers={"Location": "/other"})

    stub(monkeypatch, send)
    with pytest.raises(model.ProviderError) as e:
        model.cloud([b"test"])
    assert str(e.value) == issue and count == [1]


@pytest.mark.parametrize(
    "fault,issue",
    [
        ("timeout", "NETWORK_TIMEOUT"),
        ("offline", "NETWORK"),
        ("oversize", "INVALID_OUTPUT"),
        ("truncated", "INCOMPLETE"),
        ("wrong-role", "INCOMPLETE"),
        ("model", "INVALID_OUTPUT"),
        ("empty", "INVALID_OUTPUT"),
        ("markdown", "INVALID_OUTPUT"),
        ("choices", "INVALID_OUTPUT"),
        ("syntax", "INVALID_OUTPUT"),
    ],
)
def test_invalid_remote_response(monkeypatch, fault, issue):
    def send(req):
        data = envelope()
        if fault == "timeout":
            raise httpx.ReadTimeout("fake")
        if fault == "offline":
            raise httpx.ConnectError("unreachable")
        if fault == "oversize":
            return httpx.Response(200, content=b" " * 96001 + json.dumps(data).encode())
        if fault == "syntax":
            return httpx.Response(200, content=b"\xff")
        item = data["choices"][0]
        if fault == "wrong-role":
            item["message"]["role"] = "user"
        if fault == "truncated":
            item["finish_reason"] = "length"
        if fault == "empty":
            item["message"]["content"] = ""
        if fault == "markdown":
            item["message"]["content"] = "### answer"
        if fault == "model":
            data["model"] = "DO NOT DISPLAY"
        if fault == "choices":
            data["choices"] *= 2
        return httpx.Response(200, json=data)

    stub(monkeypatch, send)
    with pytest.raises(model.ProviderError) as e:
        model.cloud([b"test"])
    assert str(e.value) == issue


@pytest.mark.parametrize(
    "sent,received,physical,scenario,reasons",
    [
        (2500, 2400, True, "SHORT", 1),
        (2500, 2500, True, "SHORT", 0),
        (2500, 2375, True, "SHORT", 1),
        (2500, 2626, True, "SHORT", 1),
        (1500, 1401, True, "SHORT", 1),
        (1500, 1400, True, "SHORT", 1),
        (2500, None, True, "SHORT", 0),
        (2500, 1500, True, "PARTIAL", 1),
        (2500, 1000, True, "MIXED", 1),
        (2500, 1500, False, "REFUND", 0),
    ],
)
def test_weight_boundaries(sent, received, physical, scenario, reasons):
    q = advice_facts.measures(
        dict(
            case=dict(id="3", net=received, scenario=scenario),
            info=dict(physical=physical, missing=[], warnings=[]),
            order=dict(net=sent, cases=[{}], lines=[{}]),
            other=None,
            events=[],
        )
    )
    assert len(q["reasons"]) == reasons
    assert q["delta"] == (sent - received if physical and scenario == "SHORT" and received else None)
    assert q["priority"] == ("重点核对" if reasons else "常规核对")
    assert q["calibrated"] is False
    if received and received > sent and physical:
        assert "净重多" in q["reasons"][0]


@pytest.mark.parametrize("other,count", [(None, 0), (0, 0), (1, 0), (2, 1), (100, 1)])
def test_history_only_prompts_check(other, count):
    q = advice_facts.measures(
        dict(
            case=dict(id="3", net=1000),
            info=dict(physical=True, missing=["原片"], warnings=[]),
            order=dict(net=1000, cases=[{}], lines=[{}]),
            other=other,
            events=[],
        )
    )
    assert len(q["reasons"]) == count and q["priority"] == "补充材料"
    assert not {"decision", "refund", "score"} & q.keys()


@pytest.mark.parametrize(
    "change,fragment",
    [
        (dict(product="ORANGE"), "订单描述不同"),
        (dict(package="WET"), "浸湿"),
        (dict(package="TORN"), "包装破损"),
        (dict(mark="BROWN_PATCH"), "疑似外观异常"),
        (dict(defect="BREAK"), "疑似外观异常"),
        (dict(quality="GLARE"), "补拍"),
        (dict(confidence="MEDIUM", product="KIWI"), "把握不足"),
        (dict(code="SIM-S00000001"), "登记号一致"),
        (dict(code="SIM-R00000001"), "登记号不同"),
        (dict(code="SEAL-01"), "无可核对"),
        (dict(code="SHP-" + "0" * 20), "无可核对"),
    ],
)
def test_local_findings(change, fragment):
    ctx = dict(
        order=dict(lines=[dict(name="红富士苹果")], tracking="SIM-S00000001"),
        case=dict(tracking="SIM-R00000002"),
        events=[],
        scope=("SIM", "1", "2"),
    )
    result = advice_facts.findings(ctx, [dict(origin="claim")], [good(**change)])
    assert len(result) == 1 and fragment in result[0]


def test_inconsistent_pair_and_multi_item():
    sources = [dict(origin="shipping"), dict(origin="return")]
    ctx = dict(order=dict(lines=[dict(name="苹果"), dict(name="葡萄")]))
    result = advice_facts.findings(ctx, sources, [good(), good(slot=2, product="GRAPE")])
    assert len(result) == 1 and "品类没有重合" in result[0]
    assert not advice_facts.findings(ctx, sources, [good(), good(slot=2, product="UNKNOWN")])


def test_missing_session_duplicate_query(desk):
    c = desk.c["manage"]
    with httpx.Client(base_url=c.base_url, trust_env=False) as cli:
        assert cli.get("/advice/state", params=desk.scope()).status_code == 401
    assert c.get("/advice/state?source=SIM&oid=1&oid=2&cid=1").status_code == 422
    assert c.get("/advice/state", params=desk.scope(), headers={"X-User": "other"}).status_code == 401


def test_original_order_advice(desk):
    from tests.storage_service import order

    order(desk.c["service"])
    oid = desk.c["service"].get("/orders/list?source=DESK").json()["items"][0]["id"]
    case = desk.state(oid=oid, source="DESK")["cases"][0]
    scope = dict(source="DESK", oid=oid, cid=case["cid"])
    desk.post("service", "submit", note=NOTE, image=photo(), **scope)
    analysis = desk.overview(**scope)
    assert analysis["measures"]["other"] is None and analysis["photos"][0]["origin"] == "claim"
    response = desk.hint(**scope, basis=analysis["basis"], id=analysis["photos"][0]["id"])
    cmd = dict(
        **scope,
        basis=analysis["basis"],
        command_id=str(uuid4()),
        action="start",
        mode="DEMO",
        confirm=False,
        selection=[dict(id=analysis["photos"][0]["id"], area=AREA)],
        hashes=[response.headers["x-preview-sha256"]],
    )
    desk.run(cmd)
    for _ in range(100):
        if not desk.overview(**scope)["jobs"][0]["pending"]:
            break
        time.sleep(0.15)
    assert desk.overview(**scope)["jobs"][0]["result"]
    assert desk.state(oid=oid, source="DESK")["version"] == 1
    with psycopg.connect(desk.repo.env.owner) as c:
        advice_store.reconcile(c)


def test_two_sealed_stations(desk):
    from tests.trade_center import action

    client = desk.c["service"]
    original = desk.oid
    oid = action(client, "create", shop=2, buyer=17, lines=[dict(sku=1, quantity=1)])["oid"]
    desk.oid = oid
    try:
        print("AI ST-03", flush=True)
        ship = desk.collect()
        action(desk.c["shipping"], "sign", oid=oid, revision=2)
        cid = action(client, "claim", oid=oid, revision=3, cents=100, scenario="SHORT")["cid"]
        print("AI RC-02", flush=True)
        ret = desk.collect(cid)
        desk.post("service", "submit", cid, note=NOTE, image=photo())
        scope = dict(source="SIM", oid=str(oid), cid=str(cid))
        q = desk.overview(**scope)
        assert q["measures"]["captured"] == [ship["net_g"], ret["net_g"]]
        assert {p["origin"] for p in q["photos"]} == {"shipping", "return", "claim"}
        assert {p["origin"] for p in desk.overview(role="risk", **scope)["photos"]} == {"claim"}
        before = desk.state()
        selected = []
        hashes = []
        for origin in ("shipping", "return", "claim"):
            source = next(p for p in q["photos"] if p["origin"] == origin)
            args = dict(**scope, basis=q["basis"], id=source["id"])
            if origin != "claim":
                assert desk.hint(role="risk", status=403, **args)["code"] == "AI_IMAGE"
            jpg = desk.hint(**args)
            assert jpg.content == model.jpeg(desk.file("manage", source["version"], source["name"]), AREA)
            selected.append(dict(id=source["id"], area=AREA))
            hashes.append(jpg.headers["x-preview-sha256"])
        cmd = dict(
            **scope,
            action="start",
            basis=q["basis"],
            command_id=str(uuid4()),
            mode="DEMO",
            selection=selected,
            confirm=False,
            hashes=hashes,
        )
        assert desk.run(cmd, "risk", 403)["code"] == "AI_IMAGE"
        job = desk.run(cmd)["job"]
        for _ in range(150):
            check = desk.overview(**scope)["jobs"][0]
            if not check["pending"]:
                break
            time.sleep(0.1)
        assert len(check["result"]["frames"]) == 3
        note = "图二为模拟核对记录，不进入申诉包"
        desk.run(
            dict(
                **scope,
                action="feedback",
                basis=q["basis"],
                job=job,
                command_id=str(uuid4()),
                opinion="USE",
                note=note,
            )
        )
        assert desk.state() == before
        desk.post("risk", "judge", cid, note=NOTE, confirmed=True, decision="DISPUTE")
        desk.post("service", "request", cid, note=NOTE)
        desk.post("manage", "approve", cid, note=NOTE)
        desk.post("manage", "export", cid)
        pack = desk.file("manage", desk.state()["version"], "dossier.zip")
        from zipfile import ZipFile

        with ZipFile(io.BytesIO(pack)) as doc:
            for item in doc.namelist():
                raw = doc.read(item)
                assert note.encode() not in raw and job.encode() not in raw
        assert desk.overview(**scope)["jobs"][0]["phase"] == "STALE"
        with (
            psycopg.connect(desk.repo.env.owner) as c,
            pytest.raises(Problem, match="DOSSIER_INTEGRITY"),
            c.transaction(),
        ):
            c.execute(
                "update ship_dossier.dossier_file set value=substring(value from 2) where name='clips/top.ts'"
            )
            context = advice_facts.load(c, ("SIM", str(oid), str(cid)))
            advice_facts.render(c, context, {"manage"}, selected)
    finally:
        desk.oid = original


@pytest.mark.parametrize(
    "text,area,expected,reason",
    [
        ("SIM-R00000001", AREA, None, "MULTIPLE"),
        ("SIM-R00000001", [0, 0, 100, 20], "SIM-R00000001", "READ"),
        ("SIM-S00000009", [0, 0, 100, 20], "SIM-S00000009", "READ"),
        ("SIM-R00000001", [0, 80, 100, 20], "SEAL-0028", "READ"),
        ("OTHER-7813", [0, 0, 100, 20], None, "UNSUPPORTED"),
        ("SIM-R00000001", [0, 28, 100, 39], None, "NONE"),
    ],
)
def test_local_code39(text, area, expected, reason):
    from phase2.ocr import label_photo
    from pilot.dossier_pack import picture

    raw = label_photo(text, "SEAL-0028")
    image, _ = picture(base64.b64encode(raw).decode())
    assert model.barcode(model.jpeg(image, area)) == (expected, reason)


@pytest.mark.parametrize(
    "code,bar,scan,hint",
    [
        ("SIM-R00000001", "SIM-R00000002", "READ", "不同，当前编号无法判定"),
        ("SIM-R00000001", None, "MULTIPLE", "无法判定"),
        ("SIM-R00000001", None, "UNSUPPORTED", "无法判定"),
        ("SIM-R00000001", "SIM-R00000001", "READ", "登记号一致"),
        (None, "SIM-R00000001", "READ", "登记号一致"),
        (None, "SIM-R00000002", "READ", "登记号不同"),
        (None, "SEAL-0028", "READ", "无可核对"),
    ],
)
def test_conflicts_stay_unknown(code, bar, scan, hint):
    ctx = dict(order=dict(lines=[]), case=dict(tracking="SIM-R00000001"))
    result = advice_facts.findings(ctx, [dict(origin="claim")], [good(code=code, barcode=bar, scan=scan)])
    assert len(result) == 1 and hint in result[0]


def test_barcodes_and_stale_crop(desk):
    from phase2.ocr import label_photo

    desk.post(
        "service",
        "submit",
        13,
        oid=13,
        note=NOTE,
        image=base64.b64encode(label_photo("SIM-R00000013", "SEAL-0028")).decode(),
    )
    state = desk.overview(13)
    area = [0, 0, 100, 20]
    preview = desk.hint(13, 1, area=area)
    cmd = desk.new(13)
    cmd.update(
        selection=[dict(id=state["photos"][1]["id"], area=area)],
        hashes=[preview.headers["x-preview-sha256"]],
    )
    assert (
        desk.run(dict(cmd, selection=[dict(id=state["photos"][1]["id"], area=AREA)]), status=409)["code"]
        == "AI_PREVIEW"
    )
    desk.run(cmd)
    result = desk.done(13)["result"]
    assert result["frames"][0]["barcode"] == "SIM-R00000013"
    assert "SIM-R00000013" not in str(result["findings"])


def test_local_fallback_and_legacy_contract(monkeypatch):
    from tools.advice_benchmark import measure

    sample = measure(model.simulate)
    assert sample["samples"] == sample["undecided"] == 12
    assert sample["exact"] == 0 and not sample["field_validated"]
    assert sample["located"] == 0 and sample["labelled_regions"] == 9
    assert set(sample["tokens"]) == {0}
    assert len(model.PROMPT) == 64 and "JSON" in model.SYSTEM


def test_uncertain_mark_requests_review_not_a_verdict():
    result = advice_facts.findings(
        dict(order=dict(lines=[dict(name="苹果")])),
        [dict(origin="claim")],
        [good(product="ORANGE", confidence="MEDIUM", mark="FOREIGN", zone="MC")],
    )
    assert len(result) == 1 and "放大选区" in result[0] and "品类" not in result[0]


def test_queue_uses_database_clock_before_send(desk, monkeypatch):
    from datetime import timedelta
    from threading import current_thread

    activate(monkeypatch)
    clock = advice_store.clock
    calls = []

    def later(c):
        shift = 6 if current_thread().name == "wh1-visual" else 0
        return clock(c) + timedelta(seconds=shift)

    monkeypatch.setattr(advice_store, "clock", later)
    monkeypatch.setattr(model, "cloud", lambda pictures: calls.append(len(pictures)))
    desk.run(desk.new(14, mode="CLOUD"))
    result = desk.done(14)
    assert result["phase"] == "TIMEOUT" and result["issue"] == "QUEUE_TIMEOUT"
    assert not calls and not result["result"]


def test_unfinished_intent_is_readable_without_resend(desk):
    from pilot import advice_api

    n = 15
    # Exercise the same database boundary as restart with an accepted but unfinished intent.
    cmd = desk.new(n)
    with desk.repo.env.freeze, psycopg.connect(desk.repo.env.owner) as c:
        value, items = advice_api.command(
            c, desk.repo, {"manage", "approve"}, "trademanage", cmd["command_id"], cmd
        )
        assert items and value["job"] == cmd["command_id"]
    assert desk.done(n)["phase"] == "INTERRUPTED"
    assert desk.run(cmd, status=200)["replayed"]


def test_paused_cloud_cannot_publish(desk, monkeypatch):
    activate(monkeypatch)
    entered, release = Event(), Event()

    def wait(images):
        entered.set()
        if not release.wait(60):
            raise TimeoutError
        return model.simulate(images)

    monkeypatch.setattr(model, "cloud", wait)
    desk.run(desk.new(16, mode="CLOUD"))
    try:
        assert entered.wait(20)
        with desk.repo.env.freeze:
            monkeypatch.setitem(
                desk.repo.data, "switching", dict(desk.repo.data.get("switching", {}), paused=["central"])
            )
    finally:
        release.set()
    row = desk.done(16)
    assert not row["result"] and row["phase"] == "INTERRUPTED"

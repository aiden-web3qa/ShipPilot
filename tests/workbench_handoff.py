"""Live HTTP checks against isolated role grants and both stores."""

from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from lab.cluster import temporary
from lab.runtime import laboratory
from lab.server import serve
from tests.test_returns import change, create, submit
from tests.test_service import key, order, push

PATH = "/workbench/handoffs"
ACTORS = {
    "shipping": "picker",
    "service": "reviewer",
    "returns": "receiver",
    "risk": "inspector",
    "manage": "lead",
}
STATIONS = {"shipping": "ST-03", "returns": "RC-02"}


@pytest.fixture(scope="module")
def inbox(tmp_path_factory):
    with (
        temporary() as owner,
        laboratory(owner, tmp_path_factory.mktemp("roles"), pilot=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=25) as h,
    ):
        for i in range(24):
            push(h, env, order(f"batch{i:02}", tracking=f"TRK{i}")).raise_for_status()
        push(h, env, order("private", "SHOP-B"), "adapterB").raise_for_status()
        for tag in ("a", "b", "c", "d", "e", "f", "g", "h", "i", "j"):
            b = create(tag, h, env)
            if tag == "f":
                b.update(kind="REFUND_ONLY", expected_tracking=[])
            r = submit(h, env, b)
            assert r.status_code == 201, r.text
        yield env, h


def headers(lab, desk, idem=None):
    return lab[0].headers(ACTORS[desk], idem, STATIONS.get(desk))


def view(lab, desk, **params):
    r = lab[1].get(PATH, headers=headers(lab, desk), params=dict(desk=desk, **params))
    assert r.status_code == 200, r.text
    return r.json()


def action(lab, desk, code=200, idem=None, **data):
    r = lab[1].post(PATH, headers=headers(lab, desk, idem or key()), json=dict(desk=desk, **data))
    assert r.status_code == code, r.text
    return r.json()


def hand(ref, target="risk"):
    return dict(action="SEND", ref=ref, target=target, revision=1)


@pytest.mark.parametrize(
    ("actor", "desk", "device", "code"),
    [
        ("reviewer", "risk", None, 403),
        ("inspector", "service", None, 403),
        ("reviewer", "manage", None, 403),
        ("picker", "shipping", None, 403),
        ("picker", "shipping", "RC-02", 403),
        ("receiver", "returns", "ST-03", 403),
        ("reviewerB", "service", None, 404),
        ("both", "manage", None, 403),
        ("adapter", "manage", None, 403),
        ("otherPicker", "shipping", "ST-03", 404),
        ("reviewer", "unknown", None, 422),
    ],
)
def test_workbench_inbox_grants(inbox, actor, desk, device, code):
    env, h = inbox
    for method in ("GET", "POST"):
        r = h.request(
            method,
            PATH,
            headers=env.headers(actor, key(), device),
            params=dict(desk=desk),
            json=None if method == "GET" else dict(desk=desk, **hand("Ra")),
        )
        assert r.status_code == code, r.text


def test_workbench_inbox_login_and_command(inbox):
    env, h = inbox
    assert h.get(PATH, params=dict(desk="risk")).status_code == 401
    assert (
        h.post(PATH, headers=env.headers("reviewer"), json=dict(desk="service", **hand("Ra"))).status_code
        == 422
    )


@pytest.mark.parametrize("desk", ACTORS)
def test_workbench_roles_and_minimization(inbox, desk):
    d = view(inbox, desk)
    assert d["simulated"] and d["desk"] == desk and d["subjects"]
    assert "TRK" not in str(d) and "Oprivate" not in str(d)
    assert "INa" not in str(d) and "expected_tracking" not in str(d) and "token" not in str(d)
    assert all((s["kind"] == "ORDER") == (desk == "shipping") for s in d["subjects"])


def test_workbench_search_scope_and_paging(inbox):
    first = view(inbox, "shipping", q="BATCH")
    last = view(inbox, "shipping", q="batch", offset=first["next_offset"])
    rows = first["subjects"] + last["subjects"]
    assert len(set(r["ref"] for r in rows)) == len(rows) == 24
    assert last["next_offset"] is None
    assert not view(inbox, "shipping", q="%")["subjects"]
    assert not view(inbox, "shipping", q="private")["subjects"]
    action(inbox, "shipping", 404, **hand("Oprivate", "service"))


@pytest.mark.parametrize("params", [dict(q="a" * 161), dict(offset=-1), dict(box="other"), dict(page=-1)])
def test_workbench_inbox_filters(inbox, params):
    r = inbox[1].get(PATH, headers=headers(inbox, "shipping"), params=dict(desk="shipping", **params))
    assert r.status_code == 422


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        (dict(target="shipping"), 422),
        (dict(revision=True), 422),
        (dict(revision=2), 409),
        (dict(ref="lost"), 404),
        (dict(target="service"), 422),
        (dict(action="CLOSE"), 422),
        (dict(actor="lead"), 422),
        (dict(target=["risk"]), 422),
        (dict(ref="bad\0ref"), 422),
    ],
)
def test_workbench_handoff_rejects_malformed(inbox, changes, code):
    action(inbox, "service", code, **{**hand("Ra"), **changes})


def test_workbench_refund_no_receiving(inbox):
    assert not view(inbox, "returns", q="Rf")["subjects"]
    assert "returns" not in view(inbox, "service", q="Rf")["subjects"][0]["options"]
    action(inbox, "service", 422, **hand("Rf", "returns"))
    action(inbox, "returns", 422, **hand("Rf", "risk"))


def test_workbench_handoff_replay_and_recipient(inbox):
    idem = key()
    b = hand("Rb")
    r = action(inbox, "service", idem=idem, **b)
    assert action(inbox, "service", idem=idem, **b) == action(inbox, "service", **b) == r
    action(inbox, "service", 409, idem=idem, **hand("Rb", "returns"))
    item = dict(action="RECEIVE", id=r["id"])
    action(inbox, "manage", 404, **item)
    assert not any(s["id"] == r["id"] for s in view(inbox, "returns")["items"])
    assert sum(s["id"] == r["id"] for s in view(inbox, "risk")["items"]) == 1
    received = action(inbox, "risk", idem=idem, **item)
    assert action(inbox, "risk", idem=idem, **item) == received and received["state"] == "RECEIVED"
    action(inbox, "risk", 409, **item)
    for desk, box in (("risk", "history"), ("service", "sent")):
        slip = next(s for s in view(inbox, desk, box=box)["items"] if s["id"] == r["id"])
        assert slip["receiver"] == "inspector" and slip["actor"] == "reviewer" and slip["received"]
    assert view(inbox, "service", q="Rb")["subjects"][0]["revision"] == 1


def test_workbench_handoff_stale_after_cancel(inbox):
    env, h = inbox
    r = action(inbox, "service", **hand("Rc", "returns"))
    change(h, env, {"return_id": "Rc"}, "CANCEL").raise_for_status()
    action(inbox, "service", 409, **hand("Rc", "returns"))
    assert action(inbox, "returns", action="RECEIVE", id=r["id"])["state"] == "OUTDATED"
    assert (
        next(s for s in view(inbox, "returns", box="history")["items"] if s["id"] == r["id"])["state"]
        == "OUTDATED"
    )


def test_workbench_handoff_race(inbox):
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(lambda i: action(inbox, "returns", **hand("Rd", "service"))["id"], range(4)))
        assert len(set(ids)) == 1

        def submit_one(i):
            return (
                inbox[1]
                .post(
                    PATH,
                    headers=headers(inbox, "service", key()),
                    json=dict(desk="service", action="RECEIVE", id=ids[i]),
                )
                .status_code
            )

        assert sorted(pool.map(submit_one, range(4))) == [200, 409, 409, 409]


def test_workbench_inbox_history_pages(inbox):
    for i in range(22):
        action(inbox, "shipping", **hand(f"Obatch{i:02}", "manage"))
    x = view(inbox, "manage")
    y = view(inbox, "manage", page=1)
    assert x["more"] and x["pending"] >= 22 and len(x["items"]) == 20 and len(y["items"]) >= 2
    assert not set(s["id"] for s in x["items"]).intersection(s["id"] for s in y["items"])

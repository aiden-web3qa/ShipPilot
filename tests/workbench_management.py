"""Supervisor console contract. Use the same isolated DB, identities and station services as the application."""

from concurrent.futures import ThreadPoolExecutor

import httpx
import psycopg
import pytest

from core import audit
from lab.cluster import temporary
from lab.runtime import laboratory
from lab.server import serve
from tests.test_pipeline import seed
from tests.test_service import key, order, push

ROOT = "/workbench/management/"


@pytest.fixture(scope="module")
def office(tmp_path_factory):
    with (
        temporary() as owner,
        laboratory(owner, tmp_path_factory.mktemp("management"), pilot=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, timeout=20, trust_env=False) as h,
    ):
        seed(env, h)
        push(h, env, order("hidden", "SHOP-B"), "adapterB").raise_for_status()
        yield env, h


def get(office, path="state", who="lead", expected=200):
    env, h = office
    r = h.get(ROOT + path, headers=env.headers(who))
    assert r.status_code == expected, r.text[:400]
    return r.json()


def post(office, body, *, who="lead", idem=None):
    env, h = office
    return h.post(ROOT + "actions", json=body, headers=env.headers(who, idem or key()))


def update(state):
    return dict(
        action="GATE",
        revision=state["gate"]["revision"],
        enable=not state["gate"]["write_enabled"],
        reason="隔离演练",
    )


def test_manage_shop_scope(office):
    state = get(office, who="both")
    assert state["gate"]["shop_id"] == "SHOP-A"
    assert state["counts"]["orders"] == 1 and state["counts"]["cases"] == 1
    assert len(state["sites"]) == 2 and state["simulated"] and not state["production_open"]
    assert "SHOP-B" not in str(state) and "hidden" not in str(state)
    assert {u["actor_id"] for u in state["staff"]} == {
        "adapter",
        "lead",
        "both",
        "picker",
        "receiver",
        "reviewer",
        "inspector",
        "evaluator",
        "appeal",
    }


@pytest.mark.parametrize(
    ("who", "expected"),
    [("reviewer", 403), ("picker", 403), ("inspector", 403), ("receiver", 403), ("otherTenant", 404)],
)
def test_manage_no_other_roles(office, who, expected):
    get(office, who=who, expected=expected)
    get(office, "audit", who, expected)
    assert post(office, update(get(office)), who=who).status_code == expected


def test_manage_inactive_grant(office):
    env, _ = office
    with psycopg.connect(env.owner, autocommit=True) as c:
        c.execute(
            "update ship_p1.role_scope set revoked_at=now() where actor_id='both' and shop_id='SHOP-A'"
        )
        try:
            get(office, who="both", expected=404)
            assert next(u for u in get(office)["staff"] if u["actor_id"] == "both")["status"] == "REVOKED"
            assert post(office, update(get(office)), who="both").status_code == 404
        finally:
            c.execute(
                "update ship_p1.role_scope set revoked_at=null where actor_id='both' and shop_id='SHOP-A'"
            )


def test_manage_device_isolation(office):
    before = get(office)
    st = before["sites"]["ST-03"]
    assert st["device"]["serials"]["scale"] == "SIM-03" and st["device"]["last_good"]
    cmd = dict(action="TEST", station="ST-03", checked_at=st["device"]["at"])
    idem = key()
    r = post(office, cmd, idem=idem)
    assert r.status_code == 200, r.text
    assert post(office, cmd, idem=idem).json() == r.json()
    assert post(office, cmd).status_code == 409
    after = get(office)
    assert after["sites"]["RC-02"]["device"] == before["sites"]["RC-02"]["device"]
    assert after["sites"]["ST-03"]["device"]["at"] != cmd["checked_at"]


def test_manage_guarded_actions(office):
    state = get(office)
    cmd = update(state)
    for change in (
        dict(shop="SHOP-B"),
        dict(revision=True),
        dict(reason="  "),
        dict(reason="x" * 201),
        dict(enable=0),
        dict(enable=True),
    ):
        assert post(office, dict(cmd, **change)).status_code in (409, 422)
    assert post(office, dict(action="TEST", station="RC-03", checked_at="x")).status_code == 422
    assert post(office, dict(action="NOTICE", delivery_id=key(), reference="UNKNOWN-1")).status_code == 404
    assert get(office)["gate"] == state["gate"]


def test_manage_gate_interlock_and_replay(office):
    env, _ = office
    cmd = update(get(office))
    token = key()
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda _: post(office, cmd, idem=token), range(2)))
    assert replies[0].status_code == replies[1].status_code == 200
    assert replies[0].json() == replies[1].json()
    try:
        assert env.pilot_paused
        assert post(office, cmd).status_code == 409
        assert post(office, dict(cmd, reason="其他"), idem=token).status_code == 409
        paused = get(office)
        assert not paused["gate"]["write_enabled"] and not paused["gate"]["workers_enabled"]
        assert all(r["snapshot"]["shop_paused"] for r in paused["sites"].values())
    finally:
        if env.pilot_paused:
            post(office, update(get(office)), who="both").raise_for_status()
    gate = get(office)["gate"]
    assert (
        gate["write_enabled"]
        and gate["workers_enabled"]
        and not gate["submission_enabled"]
        and not gate["recycle_enabled"]
    )
    assert post(office, cmd, idem=token).json() == replies[0].json()
    assert not env.pilot_paused
    trail = get(office, "audit")
    events = [e for e in trail["events"] if e["action"] == "PILOT_GATE"]
    assert [e["actor"] for e in events[:2]] == ["both", "lead"]


def test_manage_audit_scope(office):
    trail = get(office, "audit", "both")
    assert trail["verified"] and trail["events"]
    assert "hidden" not in str(trail) and "SHOP-B" not in str(trail) and "adapterB" not in str(trail)
    assert "canonical_body" not in str(trail) and "authorization" not in str(trail).lower()
    assert any(e["action"] == "ORDER_APPLIED" for e in trail["events"])


def test_manage_audit_fails_closed(office, monkeypatch):
    raw = audit.audit_rows

    def changed(*args):
        rows = raw(*args)
        rows[-1]["actor_id"] = "damaged"
        return rows

    monkeypatch.setattr(audit, "audit_rows", changed)
    assert get(office, "audit") == {"verified": False, "events": []}

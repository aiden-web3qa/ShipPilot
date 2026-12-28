"""A real HTTP + PostgreSQL handoff from intake to a reviewer in the same shop."""

import httpx
import pytest

from core.common import now, utc
from lab.cluster import temporary
from lab.replay import read
from lab.runtime import laboratory
from lab.server import serve
from tests.test_service import key
from tests.test_workflow24 import post

BASE = "/workbench/cases"


@pytest.fixture(scope="module")
def desk(tmp_path_factory):
    with (
        temporary() as owner,
        laboratory(owner, tmp_path_factory.mktemp("workbench-case"), pilot=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=25) as h,
    ):
        pair = (env, h)
        order = read("02")["exchanges"][0]["body"]
        post(pair, "orders/events", order, "adapter")
        for shop, actor in [("A", "adapter"), ("B", "adapterB")]:
            if shop == "B":
                order.update(shop_id="SHOP-B", order_id="OTHER", external_order_no="other", event_id=key())
                pack = order["packages"][0]
                pack.update(package_id="other", tracking_no="OUT-0400")
                pack["lines"][0].update(package_line_id="other")
                post(pair, "orders/events", order, actor)
            post(
                pair,
                "returns",
                dict(
                    return_id="DESK-" + shop,
                    external_return_no="sim-" + shop,
                    shop_id=order["shop_id"],
                    order_id=order["order_id"],
                    platform="DEMO",
                    kind="RETURN_REFUND",
                    reason_code="QUANTITY",
                    expected_tracking=["IN-PRIVATE-9016"],
                    occurred_at=utc(now()),
                    deadline_at=None,
                    event_id=key(),
                    lines=[
                        dict(
                            package_line_id=order["packages"][0]["lines"][0]["package_line_id"], quantity=1
                        )
                    ],
                ),
                actor,
                201,
            )
        yield pair


def read_case(desk, path="", who="reviewer"):
    env, h = desk
    return h.get(BASE + path, headers=env.headers(who))


def test_case_list_keeps_supervisor_in_selected_shop(desk):
    response = read_case(desk, who="both")
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    data = response.json()
    assert [r["return_id"] for r in data["rows"]] == ["DESK-A"]
    assert [line["order_id"] for line in data["lines"]] == ["O-2601"]
    assert data["lines"][0]["available"] == 0
    assert "IN-PRIVATE" not in response.text


@pytest.mark.parametrize(
    "who", ["reviewerB", "adapter", "inspector_wrong", "receiver", "evaluator", "otherTenant"]
)
def test_case_read_denies_invalid_scope(desk, who):
    env, h = desk
    for path in ("", "/DESK-A"):
        resp = h.get(BASE + path, headers={} if who == "inspector_wrong" else env.headers(who))
        assert resp.status_code in (401, 403, 404)
        assert "IN-PRIVATE" not in resp.text and "O-2601" not in resp.text


def test_case_id_outside_current_shop(desk):
    assert read_case(desk, "/DESK-B", "both").status_code == 404
    assert read_case(desk, "/missing").status_code == 404


def test_case_detail_tracks_handoff_and_release(desk):
    path = "/DESK-A"
    live = read_case(desk, path)
    assert live.status_code == 200 and "IN-PRIVATE" not in live.text
    old = live.json()
    assert old["materials"]["expected_tracking_masked"] == ["***9016"]
    assert old["materials"]["pending"][0]["reason"] == "核实截止时间"
    assert old["latest_eval"] is None or old["latest_eval"]["is_shadow_mode"] is False
    req = dict(
        action="REQUEST_INFO",
        case_version=old["version"],
        reason="核对称量记录",
        evidence_ids=[],
        eval_id=(old["latest_eval"] or {}).get("eval_id"),
    )
    post(desk, "returns" + path + "/reviews", req, "reviewer")
    post(desk, "returns" + path + "/reviews", req, "reviewer", 409)
    new = read_case(desk, path, "lead").json()
    assert new["status"] == "NEED_INFO"
    assert new["actions"][0]["reason"] == req["reason"]
    assert new["materials"]["case_version"] == new["version"] == old["version"] + 1
    assert {a["reason"] for a in new["materials"]["pending"]} == {"请求补证", "核实截止时间"}
    post(
        desk,
        "returns" + path + "/reviews",
        dict(req, case_version=new["version"], action="CANCEL"),
        "reviewer",
    )
    queue = read_case(desk).json()
    assert queue["lines"][0]["available"] == 1 and queue["rows"][0]["pending"] == 0
    assert read_case(desk, path).json()["lines"][0]["released"] == 1

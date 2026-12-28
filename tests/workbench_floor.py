"""Exercise actual sealed manifests, limited receiver view and station separation."""

import httpx
import pytest

from core.common import now, utc
from lab.cluster import temporary
from lab.runtime import laboratory
from lab.server import serve
from tests.test_pipeline import make_session, seed
from tests.test_returns import create, submit
from tests.test_workflow24 import post

RC = "RC-02"


@pytest.fixture(scope="module")
def floor(tmp_path_factory):
    with (
        temporary() as db,
        laboratory(db, tmp_path_factory.mktemp("floor"), pilot=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=40) as h,
    ):
        seed(env, h)
        refund: dict = dict(create("floor", h, env), kind="REFUND_ONLY", expected_tracking=[])
        submit(h, env, refund).raise_for_status()
        yield env, h


@pytest.fixture(scope="module")
def sealed(floor):
    env, h = floor
    eid = make_session(env, h, RC, label="RETURN-03", unpack=True)
    return eid


def read(floor, code=200, actor="receiver", station=RC, **params):
    env, h = floor
    r = h.get("/floor/returns", headers=env.headers(actor, None, station), params=params)
    assert r.status_code == code, r.text
    return r.json()


@pytest.mark.parametrize(
    ("who", "site", "code"),
    [
        ("picker", "ST-03", 403),
        ("receiver", "ST-03", 403),
        ("receiver", None, 403),
        ("lead", None, 403),
        ("reviewer", None, 403),
    ],
)
def test_workbench_floor_no_other_station(floor, who, site, code):
    read(floor, code, who, site)


def test_workbench_floor_scope(floor):
    items = read(floor)["items"]
    assert len(items) == 1 and items[0]["tails"] == ["9016"] and "IN-9016" not in str(items)
    assert not read(floor, after="R-01")["items"]
    read(floor, 404, rid="Rfloor")
    read(floor, 404, rid="missing")
    read(floor, 422, eid="bad-id")


def test_workbench_floor_offline(floor):
    env, _ = floor
    env.supervisor.offline.add(RC)
    try:
        read(floor, 409)
    finally:
        env.supervisor.offline.discard(RC)


def test_workbench_floor_archive_and_inspection(floor, sealed):
    env, h = floor
    headers = {"X-Lab-Key": env.session}
    path = "/lab/archive/" + sealed
    assert h.get("/lab/archive?station=ST-03", headers=headers).json()["rows"] == []
    assert h.post(path + "?station=ST-03", headers=headers, json={}).status_code == 404
    assert h.get("/lab/archive?station=RC-02", headers=headers).json()["rows"][0]["id"] == sealed
    h.post(path + "?station=RC-02", headers=headers, json={}).raise_for_status()
    case = read(floor, eid=sealed)
    assert case == read(floor, rid="R-01")
    assert "latest_eval" not in case and "IN-9016" not in str(case)
    lot = case["lots"][0]
    assert lot["id"] == sealed and lot["net"] == 2100 and lot["gross"] == 2280
    assert lot["custody"] == {"slot": "R-29", "hand_off_id": "RUN-29"}
    receipt = post(
        floor,
        "returns/R-01/receipts",
        dict(
            local_ticket_id=lot["ticket"],
            evidence_id=sealed,
            mapping_version=lot["mapping"],
            hand_off_id="RUN-29",
            storage_slot="R-29",
            received_at=utc(now()),
            case_version=case["version"],
        ),
        "receiver",
        201,
    )
    for i in [1, 2]:
        view = read(floor, eid=sealed)
        post(
            floor,
            "returns/R-01/inspections",
            dict(
                case_version=view["version"],
                evidence_id=sealed,
                intake_id=receipt["intake_id"],
                weight_version=lot["weight"],
                input_version=i,
                asset_ids=lot["assets"],
                condition_notes=["check " + str(i)],
                observed_tracking="IN-9016",
                observed_seal=None,
                scope="FULL",
            ),
            "receiver",
            202,
        )
    rows = read(floor, eid=sealed)["lots"][0]["history"]
    assert [r["revision"] for r in rows] == [2, 1]
    assert rows[0]["notes"] == ["check 2"]

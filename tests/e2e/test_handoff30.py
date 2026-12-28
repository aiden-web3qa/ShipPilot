from datetime import timedelta
from unittest.mock import patch

import psycopg
import pytest

from core import cases, grants
from core.common import digest, now, utc
from tests.test_delivery30 import complete, export, pull
from tests.test_service import key
from tests.test_workflow24 import get, post
from tests.test_workflow24 import warehouse as warehouse
from tests.traces30 import save


@pytest.fixture(scope="module")
def setup30(warehouse):
    # Only a synthetic receipt and a dedicated mock approval. Never submit externally.
    from edge.seal import canonical

    env, h = warehouse

    def simulated_clock(m):
        m["clock_status"] = "SYNCED"
        return canonical(m)

    with patch("edge.seal.canonical", simulated_clock):
        return complete(warehouse)


def test_D27_approved_synthetic_handoff(warehouse, setup30):
    env, h = warehouse
    case, req, assets = setup30
    req.update(purpose="SUBMISSION", platform="PDD", approval_id=key())
    with env.app.state.db.transaction("DEMO") as c:
        seal = grants.stamp(c, cases.case(c, "R-01"))[2]
    with psycopg.connect(env.owner) as c:
        c.execute(
            "update ship_p1.service_gate set submission_enabled=true where tenant_id='DEMO' and shop_id='SHOP-A'"
        )
        c.execute(
            "insert into ship_p1.export_approval values('DEMO',%s,'SHOP-A',%s,'mock-platform','both',now()+interval '1 hour',null)",
            (req["approval_id"], digest([req, seal])),
        )
    j = export(warehouse, req)
    assert j["status"] == "READY", j
    path = "exports/" + j["export_id"]
    b = dict(
        export_version=j["version"], purpose="SUBMISSION", recipient_ref="mock-platform", reason="模拟交付"
    )
    post(warehouse, path + "/grants", dict(b, recipient_ref="other"), "lead", 403)
    g = post(warehouse, path + "/grants", b, "lead", 201)
    raw = pull(warehouse, g).content
    from worker.bundle import verify

    manifest = verify(raw, env.exports.key.public_key())
    image = next(i for i in manifest["files"] if i["name"].endswith(".png"))
    proof = dict(
        export_version=j["version"],
        reference="SYNTHETIC-REF",
        submitted_at=utc(now()),
        recipient_ref=b["recipient_ref"],
        files=[dict(name=image["name"], sha256=image["sha256"])],
    )
    post(
        warehouse,
        path + "/deliveries",
        dict(proof, files=[dict(name=image["name"], sha256=j["zip_sha256"])]),
        "lead",
        422,
    )
    delivered = post(warehouse, path + "/deliveries", proof, "lead", 201)
    assert post(warehouse, path + "/deliveries", proof, "lead", 201) == delivered
    assert (
        post(
            warehouse,
            path + "/revocations",
            dict(export_version=j["version"], reason="模拟平台要求更正"),
            "lead",
        )["status"]
        == "REVOKED"
    )
    assert pull(warehouse, g, span="bytes=10-").status_code == 404
    with env.app.state.db.transaction("DEMO") as c:
        correction = c.execute(
            "select * from correction where delivery_id=%s", (delivered["delivery_id"],)
        ).fetchone()
        assert correction["recipient_ref"] == "mock-platform" and correction["owner_id"]
        assert c.execute(
            "select correction_due from delivery where delivery_id=%s", (delivered["delivery_id"],)
        ).fetchone()["correction_due"]
    from core.common import Problem
    from core.uow import Context

    did = delivered["delivery_id"]

    def register(actor, ticket):
        with env.app.state.db.transaction("DEMO") as c:
            return grants.notice(c, Context("DEMO", actor, key()), did, ticket)

    with pytest.raises(Problem):
        register("reviewerB", "SIM-TICKET")

    def notices():
        page = h.get("/lab/ops", headers={"X-Lab-Key": env.session})
        assert page.is_success
        return [row["delivery_id"] for row in page.json()["notices"]]

    assert did in notices()
    recorded = h.post(
        "/lab/notices",
        headers={"X-Lab-Key": env.session},
        json=dict(delivery_id=did, reference="SIM-TICKET"),
    )
    assert recorded.is_success, recorded.text
    reported = recorded.json()
    assert did not in notices()
    assert reported["notified_at"] and register("lead", "SIM-TICKET") == reported
    with pytest.raises(Problem):
        register("lead", "OTHER")
    save(
        "mock-delivery.json",
        dict(
            simulation=True,
            external_contact=False,
            registered=proof,
            correction=correction,
            simulation_record=reported,
        ),
    )


def test_D26_changed_during_render(warehouse, setup30):
    env, h = warehouse
    from lab.replay import read

    with env.app.state.db.transaction("DEMO") as c:
        eid = str(c.execute("select evidence_id from evidence limit 1").fetchone()["evidence_id"])
    job = post(
        warehouse,
        "exports",
        dict(read("02")["exchanges"][19]["body"], case_version=1, evidence_ids=[eid]),
        "lead",
        202,
    )
    before = env.exports.build

    def race(s):
        output = before(s)
        post(
            warehouse,
            "evidence/" + eid + "/holds",
            dict(
                action="HOLD",
                expected_version=2,
                reason="争议",
                hold_id=None,
                review_at=utc(now() + timedelta(hours=1)),
            ),
            "both",
        )
        return output

    with patch.object(env.exports, "build", race):
        assert env.exports.once()
    assert get(warehouse, "exports/" + job["export_id"], "lead")["status"] == "REVOKED"

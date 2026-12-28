from copy import deepcopy
from datetime import datetime, timedelta
from uuid import uuid4

import httpx
import psycopg
import pytest
from psycopg.types.json import Jsonb

from core.common import digest
from lab.cluster import temporary
from lab.replay import read
from lab.runtime import laboratory
from lab.server import serve


@pytest.fixture(scope="module")
def history(tmp_path_factory):
    from lab.runtime import ACTORS

    xs = read("02")["exchanges"]
    with (
        temporary() as pg,
        laboratory(pg, tmp_path_factory.mktemp("history")) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, timeout=20, trust_env=False) as h,
    ):
        try:
            with psycopg.connect(pg) as c:
                c.execute("set local search_path=ship_p1,pg_catalog")
                for i in (1, 8):
                    m = xs[i]["body"]["manifest"]
                    st = m["station_id"]
                    who = m["operator_id"]
                    role = "PACKER" if i == 1 else "RECEIVER"
                    ACTORS[who] = ("DEMO", role, ["SHOP-A"])
                    c.execute(
                        "insert into role_scope values('DEMO',%s,%s,'WH1','SHOP-A',clock_timestamp()+interval '1 day',null)",
                        (who, role),
                    )
                    c.execute(
                        "update station set config_sha256=%s where station_id=%s", (m["config_sha256"], st)
                    )
                    at = datetime.fromisoformat(m["recorded_at"])
                    c.execute(
                        """insert into shift_ticket(tenant_id,ticket_id,station_id,actor_id,not_before,expires_at,body,key_id,signature_b64,boot_id) values('DEMO',%s,%s,%s,%s,%s,%s,'history','simulation',%s)""",
                        (
                            m["shift_ticket_id"],
                            st,
                            who,
                            at - timedelta(minutes=1),
                            at + timedelta(minutes=2),
                            Jsonb(
                                dict(config_sha256=m["config_sha256"], allowed_actions=["CAPTURE", "SEAL"])
                            ),
                            m["boot_id"],
                        ),
                    )
            for i in [0, 7]:
                r = h.post(xs[i]["path"], json=xs[i]["body"], headers=env.headers("adapter", str(uuid4())))
                assert r.is_success, r.text
            yield env, h
        finally:
            ACTORS.pop("OP-01", None)
            ACTORS.pop("OP-02", None)


def submit(history, b):
    env, h = history
    m = b["manifest"]
    return h.post(
        "/v1/evidence", json=b, headers=env.headers(m["operator_id"], str(uuid4()), m["station_id"])
    )


@pytest.mark.parametrize("idx", [1, 8])
def test_D16_historical_registration_and_replay(history, idx):
    env, h = history
    b = read("02")["exchanges"][idx]["body"]
    m = b["manifest"]
    r = submit(history, b)
    assert r.status_code == 201, r.text
    result = r.json()
    assert (
        result["binding"] == "BOUND" and result["integrity"] == "REGISTERED" and result["receipt"] is None
    )
    assert result["completeness"] == "PARTIAL" and result["missing_items"]
    assert submit(history, b).json() == result
    assert (
        submit(
            history, dict(b, order_id=None, package_id=None, return_id=None, mapping_version=None)
        ).status_code
        == 409
    )
    path = "/v1/evidence/" + m["evidence_id"]
    assert h.get(path, headers=env.headers("reviewerB")).status_code == 404
    assert h.get(path + "/download", headers=env.headers("reviewer")).status_code in (403, 404, 405)
    assert h.get(path, headers=env.headers("reviewer")).json() == result
    bad = deepcopy(b)
    bad["manifest"]["local_ticket_id"] = "CHANGED"
    bad["manifest_sha256"] = digest(bad["manifest"])
    assert submit(history, bad).status_code == 409


def test_D16_unclaimed_and_window(history):
    b = read("09")["unclaimed"]
    r = submit(history, b)
    assert r.status_code == 201, r.text
    assert r.json()["binding"] == "UNBOUND" and r.json()["mapping_version"] == 0
    assert submit(history, dict(b, manifest_sha256="a" * 64)).status_code == 422
    bad = deepcopy(b)
    m = bad["manifest"]
    m["session_id"] = str(uuid4())
    m["evidence_id"] = str(uuid4())
    m["assets"][0]["asset_id"] = str(uuid4())
    m["recorded_at"] = "2026-12-02T00:00:00Z"
    bad["manifest_sha256"] = digest(m)
    r = submit(history, bad)
    assert r.status_code == 201 and r.json()["integrity"] == "QUARANTINED", r.text
    env, h = history
    head = env.headers("OP-02", None, "RC-02")
    page = h.get("/v1/evidence?limit=1", headers=head)
    assert page.is_success, page.text
    cur = page.json()["next_cursor"]
    assert cur
    path = "/v1/evidence?cursor=" + cur
    assert h.get(path, headers=head).is_success
    assert h.get(path, headers=env.headers("reviewer")).status_code == 409


def test_D16_parent_and_bad_return(history):
    b = read("02")["exchanges"][8]["body"]
    assert submit(history, b).is_success
    m = b["manifest"]
    b["parent_evidence_id"] = m["evidence_id"]
    m.update(session_id=str(uuid4()), evidence_id=str(uuid4()))
    m["assets"][0]["asset_id"] = str(uuid4())
    m["scan_value"] = "BAD"
    b["manifest_sha256"] = digest(m)
    assert submit(history, b).status_code == 409
    m["scan_value"] = "IN-9016"
    b["manifest_sha256"] = digest(m)
    assert submit(history, b).status_code == 201

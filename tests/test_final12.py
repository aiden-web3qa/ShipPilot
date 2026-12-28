from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import psycopg

from lab.replay import Tape
from tests.test_returns import balance, create, submit
from tests.test_service import key, order, push


def test_D11_service_error_field(env, http):
    def call(b, who="picker"):
        return http.post("/v1/weights/check", headers=env.headers(who, key()), json=b)

    body = deepcopy(Tape().steps[1]["body"]["manifest"]["weight"])
    assert call(body).json() == {"net_g": 1800, "disposition": "MANUAL_REVIEW"}
    for point in body["weighing_trace_json"]:
        point["device_stable"] = True
    assert call(body).json() == {"net_g": 1800, "disposition": "OK"}
    assert call(body, "adapter").status_code == 403
    wrong = call(dict(body, net_weight_g=1500))
    assert (
        wrong.status_code == 422
        and wrong.json()["field"] == "net_weight_g"
        and wrong.json()["code"] == "WEIGHT_MISMATCH"
    )
    assert call(dict(body, lock_seq=None)).json()["disposition"] == "MANUAL_REVIEW"
    assert call(dict(body, ice_g=None)).status_code == 422
    unknown = dict(body, ice_g=None, net_weight_g=None, tare_source="UNKNOWN", has_ice_pack=None)
    assert call(unknown).json()["disposition"] == "MANUAL_REVIEW"


def test_D07_cross_order_and_quantity_rollback(env, http):
    obj = order("multi", tracking="A1")
    obj["packages"].append(order("zzMulti", tracking="A2")["packages"][0])
    assert push(http, env, obj).is_success
    a = create("notThis", http, env)
    a["lines"] = [dict(package_line_id="Lmulti", quantity=2), dict(package_line_id="LzzMulti", quantity=3)]
    assert submit(http, env, a).status_code == 409
    a.update(order_id=obj["order_id"], event_id=key())
    assert submit(http, env, a).status_code == 409
    with psycopg.connect(env.owner) as c:
        assert c.execute("select reserved from ship_p1.parcel_line where order_id='Omulti'").fetchall() == [
            (0,),
            (0,),
        ]
        assert (
            c.execute("select 1 from ship_p1.source_event where event_id=%s", (a["event_id"],)).fetchone()
            is None
        )


def test_D07_concurrent_source_replay(env, http):
    a = create("concurrent", http, env)
    with ThreadPoolExecutor(max_workers=3) as ex:
        replies = list(ex.map(lambda _: submit(http, env, a), range(3)))
    assert all(r.status_code == 201 and r.json() == replies[0].json() for r in replies)
    assert balance(env, a) == (1, 1, 0)
    with psycopg.connect(env.owner) as c:
        assert (
            c.execute(
                "select count(*) from ship_p1.outbox where resource_id=%s and event_type='RETURN_OPEN'",
                (a["return_id"],),
            ).fetchone()[0]
            == 1
        )

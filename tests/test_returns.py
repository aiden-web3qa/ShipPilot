from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import psycopg

from tests.test_service import find, key, order, push


def create(tag, http, env, quantity=1):
    item = order("r" + tag)
    line = item["packages"][0]["lines"][0]
    line["quantity"] = quantity
    assert push(http, env, item).json()["status"] == "APPLIED"
    return dict(
        return_id="R" + tag,
        external_return_no="X" + tag,
        shop_id="SHOP-A",
        platform="DEMO",
        order_id=item["order_id"],
        kind="RETURN_REFUND",
        event_id=key(),
        occurred_at=item["occurred_at"],
        deadline_at=None,
        expected_tracking=["IN" + tag],
        reason_code="SHORT",
        lines=[dict(package_line_id=line["package_line_id"], quantity=1)],
    )


def submit(http, env, b, who="adapter", idem=None):
    return http.post("/v1/returns", json=b, headers=env.headers(who, idem or key()))


def change(http, env, b, action, version=1, ref=None, who="adapter", event=None):
    item = dict(
        action=action,
        event_id=event or key(),
        expected_version=version,
        reference=ref,
        reason="test action",
    )
    return http.post(
        "/v1/returns/" + b["return_id"] + "/settlements", json=item, headers=env.headers(who, key())
    )


def balance(env, b):
    with psycopg.connect(env.owner) as c:
        return c.execute(
            "select qty,reserved,consumed from ship_p1.parcel_line where order_id=%s", (b["order_id"],)
        ).fetchone()


def test_D07_one_winner_double_cancel(env, http):
    a = create("race", http, env)
    b = dict(a, return_id="race2", event_id=key(), external_return_no="RACE-B")
    barrier = Barrier(2)

    def send(x):
        barrier.wait(timeout=5)
        return submit(http, env, x)

    with ThreadPoolExecutor(max_workers=2) as pool:
        res = list(pool.map(send, [a, b]))
    assert sorted(r.status_code for r in res) == [201, 409]
    won = a if res[0].status_code == 201 else b
    assert balance(env, a) == (1, 1, 0)
    event = key()
    for _ in range(2):
        r = change(http, env, won, "CANCEL", event=event)
        assert r.status_code == 200 and r.json()["version"] == 2
    assert change(http, env, won, "CANCEL", 2).json()["version"] == 2
    assert balance(env, won) == (1, 0, 0)
    with psycopg.connect(env.owner) as c:
        assert c.execute(
            "select reserved,released from ship_p1.return_line where order_id=%s", (won["order_id"],)
        ).fetchall() == [(0, 1)]


def test_D07_refund_only_and_queue(http, env):
    a: dict = dict(create("only", http, env), kind="REFUND_ONLY", expected_tracking=[])
    r = submit(http, env, a)
    assert r.status_code == 201, r.text
    case = r.json()
    assert case["status"] == "IN_REVIEW" and case["latest_eval"] is None
    assert case["version"] == case["round_no"] == 1 and "DEADLINE" in case["missing_items"]
    assert submit(http, env, a).json() == case
    h = env.headers("reviewer")
    assert http.get("/v1/returns/" + a["return_id"], headers=h).json() == case
    page = http.get("/v1/returns?status=IN_REVIEW", headers=h).json()
    assert (
        "无退件，按申请材料审核"
        in next(x for x in page["items"] if x["return_id"] == a["return_id"])["next_action"]
    )
    assert submit(http, env, dict(a, expected_tracking=["X"], event_id=key())).status_code == 422
    assert submit(http, env, dict(a, reason_code="X")).status_code == 409
    assert submit(http, env, a, "adapterB").status_code == 403
    assert http.get("/v1/returns/" + a["return_id"], headers=env.headers("reviewerB")).status_code == 404
    assert not find(http, env, "INonly", purpose="RETURN").json()["candidates"]


def test_D07_correction_and_consumption(http, env):
    a = create("done", http, env, 2)
    a["lines"] *= 2
    assert submit(http, env, a).json()["status"] == "WAIT_RETURN"
    assert balance(env, a) == (2, 2, 0)
    assert change(http, env, a, "FULFILL", who="picker").status_code == 403
    event = key()
    for _ in range(2):
        assert change(http, env, a, "FULFILL", event=event).json()["status"] == "CLOSED"
    assert balance(env, a) == (2, 0, 2)
    assert change(http, env, a, "CANCEL", 2).status_code == 409
    assert change(http, env, a, "COMPENSATE", 2, key()).status_code == 409
    assert change(http, env, a, "COMPENSATE", 2, event).json()["version"] == 3
    assert balance(env, a) == (2, 0, 0)
    assert change(http, env, a, "COMPENSATE", 3, event).status_code == 409


def test_D07_roll_back_whole_case(http, env):
    a = create("rollback", http, env)
    a["lines"].append(dict(package_line_id="ZZZ", quantity=1))
    assert submit(http, env, a).status_code == 409
    assert balance(env, a) == (1, 0, 0)
    with psycopg.connect(env.owner) as c:
        assert (
            c.execute("select 1 from ship_p1.return_case where return_id=%s", (a["return_id"],)).fetchone()
            is None
        )


def test_D07_snapshot_scoped_cursor(http, env):
    for i in range(2):
        assert submit(http, env, create("page" + str(i), http, env)).is_success
    h = env.headers("reviewer")
    page = http.get("/v1/returns?status=WAIT_RETURN&limit=1", headers=h).json()
    cur = page["next_cursor"]
    assert cur
    assert submit(http, env, create("later", http, env)).is_success
    path = "/v1/returns?status=WAIT_RETURN&cursor=" + cur
    assert http.get(path, headers=env.headers("reviewerB")).status_code == 409
    rest = http.get(path, headers=h).json()
    assert page["resume_cursor"] == rest["resume_cursor"]
    assert not any(row["return_id"] == "Rlater" for row in rest["items"])
    assert http.get("/v1/returns?limit=0", headers=h).status_code == 422

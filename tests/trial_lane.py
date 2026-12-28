"""H08 admission tests on real SQLite and PostgreSQL. All stores are disposable."""

from contextlib import contextmanager
from datetime import timedelta

import psycopg
import pytest

from core.common import Problem, now, utc
from edge.runtime import transaction
from lab.replay import read
from pilot import trial_lane as lane
from pilot.persist_service import Repository, locked
from tests.identity_floor import (
    RC,
    SHIP,
    command,
    get,
    issue,
    post,
    recording,
    scan,
    status,
    wait_recording,
)
from tests.identity_floor import line as line
from tests.storage_service import order, users
from tests.test_service import key
from tests.test_service import order as sale


def plan(station=SHIP, **changes):
    return (
        dict(
            id=key(),
            station=station,
            orders=["O-2601"],
            start=utc(now() - timedelta(minutes=20)),
            end=utc(now() + timedelta(hours=1)),
            limit=2,
        )
        | changes
    )


@contextmanager
def assigned(line, station=SHIP, **fields):
    env, crew = line
    batch = plan(station, **fields)
    active = [batch]
    lane.install(env, lambda *args: active[0])
    operator = crew["sender1" if station == SHIP else "recv1"]
    try:
        yield env, crew, operator, issue(operator)["shift_ticket_id"], batch, active
    finally:
        lane.install(env, lambda *args: None)


def accept(h, tid, pending, label, code=202):
    return post(
        h,
        "/edge/v1/scans/" + pending["scan_id"] + "/accept",
        dict(
            command_id=key(),
            station_version=status(h)["station_version"],
            shift_ticket_id=tid,
            confirmed_ticket=label,
        ),
        code,
    )


@pytest.mark.parametrize("values", [None, 1, "O-2601", [], [1], [None], [""], [" "], ["A\nB"], ["B", "B"]])
def test_h08_orders_reject_malformed_or_repeated(values):
    with pytest.raises(Problem, match="TRIAL_ORDERS"):
        lane.check_orders(None, {"orders": values})


def test_h08_catalog_filters_foreign_shops_and_tenants(line):
    env, _ = line
    with psycopg.connect(env.owner) as db:
        db.execute("""insert into ship_p1.sale_order values
            ('DEMO','H08-foreign-shop','DEMO','SHOP-B','EXT-OTHER',1,clock_timestamp()),
            ('T2','H08-foreign-tenant','DEMO','SHOP-A','EXT-OTHER',1,clock_timestamp())""")
    items = lane.catalog(env)
    assert "O-2601" in items and not any(i.startswith("H08-foreign-") for i in items)
    assert "OUT-0081" not in str(items)
    lane.check_orders(env, plan())
    for foreign in ("H08-foreign-shop", "H08-foreign-tenant", "H08-no-such-id"):
        with pytest.raises(Problem, match="TRIAL_ORDERS"):
            lane.check_orders(env, plan(orders=["O-2601", foreign]))


@pytest.mark.parametrize(("station", "tracking"), [(SHIP, "IN-9016"), (RC, "OUT-0081"), (SHIP, "EXCLUDED")])
def test_h08_scan_cannot_cross_directions_or_orders(line, station, tracking):
    with assigned(line, station) as (env, _, h, tid, batch, _):
        before = status(h)["station_version"]
        assert scan(h, tid, "NO-BOX", tracking, 403)["code"] == "TRIAL_SCOPE"
        assert not lane.busy(env, station) and lane.usage(env, batch) == 0
        assert status(h)["station_version"] == before


def test_h08_whitelist_applies_to_every_candidate_before_selection(line):
    with assigned(line) as (env, crew, h, tid, batch, _):
        one = sale("-H08-A", tracking="OUT-AMBIGUOUS")
        two = sale("-H08-B", tracking="OUT-AMBIGUOUS")
        post(crew["desk1"], "/v1/orders/events", one)
        assert scan(h, tid, "X-AMB", "OUT-AMBIGUOUS", 403)["code"] == "TRIAL_SCOPE"
        batch["orders"] = [one["order_id"]]
        post(crew["desk1"], "/v1/orders/events", two)
        assert scan(h, tid, "X-AMB", "OUT-AMBIGUOUS", 409)["code"] == "TRIAL_AMBIGUOUS"
        assert not lane.busy(env, SHIP)


def test_h08_renew_ticket_after_clock_in_and_finish_after_end(line):
    with assigned(line, RC) as (env, _, h, tid, batch, _):
        batch["signed_in"] = utc(now())
        assert scan(h, tid, "IN-X", code=409)["code"] == "TRIAL_TICKET"
        fresh = issue(h)["shift_ticket_id"]
        sid = recording(h, fresh, "IN-X")
        assert lane.usage(env, batch) == 1
        batch["end"] = utc(now())
        command(h, sid, fresh, "ABORT", reason="试点已结束，交由主管登记")
        assert scan(h, fresh, "IN-Y", code=409)["code"] == "TRIAL_WINDOW"
        assert not lane.busy(env, RC)


def test_h08_pending_requires_original_scope_and_resolved_route(line):
    second = sale("-H08-WAIT", tracking="OUT-ALSO")
    with assigned(line, orders=["O-2601", second["order_id"]]) as (env, crew, h, tid, batch, active):
        post(crew["desk1"], "/v1/orders/events", second)
        sid = recording(h, tid, "OUT-FIRST")
        assert scan(h, tid, "OUT-MISS", "OUT-NOT-LISTED", 403)["code"] == "TRIAL_SCOPE"
        assert scan(h, tid, "OUT-FIRST")["outcome"] == "DUPLICATE"
        waiting = scan(h, tid, "OUT-SECOND", "OUT-ALSO")
        assert waiting["outcome"] == "WAITING" and lane.usage(env, batch) == 1
        assert scan(h, tid, "OUT-THIRD", "OUT-ALSO", 409)["code"] == "TRIAL_WAITING"
        command(h, sid, tid, "ABORT", reason="复验交接")
        assert lane.busy(env, SHIP)
        assert scan(h, tid, "OUT-THIRD", code=409)["code"] == "TRIAL_WAITING"
        for changed in (batch | dict(id=key()), None):
            active[0] = changed
            assert accept(h, tid, waiting, "OUT-SECOND", 409)["code"] == "TRIAL_WAITING"
        active[0] = batch
        assert accept(h, tid, waiting, "WRONG", 409)["code"] == "CHECK_PHYSICAL_TICKET"
        accepted = accept(h, tid, waiting, "OUT-SECOND")
        new = wait_recording(h, accepted["session_id"])
        assert lane.usage(env, batch) == 2
        command(h, new, tid, "ABORT", reason="交班")
        assert scan(h, tid, "OUT-FULL", code=409)["code"] == "TRIAL_LIMIT"
        assert not lane.busy(env, SHIP)


def test_h08_waiting_cannot_skip_confirmation_with_spare_capacity(line):
    second = sale("-H08-RETRY", tracking="OUT-RETRY")
    third = sale("-H08-SPARE", tracking="OUT-SPARE")
    with assigned(line, orders=["O-2601", second["order_id"], third["order_id"]], limit=3) as (
        env,
        crew,
        h,
        tid,
        batch,
        _,
    ):
        for item in (second, third):
            post(crew["desk1"], "/v1/orders/events", item)
        sid = recording(h, tid, "RETRY-A")
        waiting = scan(h, tid, "RETRY-B", "OUT-RETRY")
        assert waiting["outcome"] == "WAITING"
        command(h, sid, tid, "ABORT", reason="交接前结束上一件")
        before = status(h)["station_version"]
        for label, value in (("RETRY-B", "OUT-RETRY"), ("RETRY-X", "OUT-RETRY"), ("RETRY-B", "OUT-SPARE")):
            assert scan(h, tid, label, value, 409)["code"] == "TRIAL_WAITING"
            assert status(h)["station_version"] == before and lane.usage(env, batch) == 1
        hit = accept(h, tid, waiting, "RETRY-B")
        sid = wait_recording(h, hit["session_id"])
        assert lane.usage(env, batch) == 2
        command(h, sid, tid, "ABORT", reason="正常交接后停止")
        assert not lane.busy(env, SHIP)


def test_h08_waiting_changed_tracking_recheck_then_supervisor_clear(line):
    second = sale("-H08-CHANGE", tracking="OUT-CHANGE")
    with assigned(line, orders=["O-2601", second["order_id"]]) as (env, crew, h, tid, batch, _):
        post(crew["desk1"], "/v1/orders/events", second)
        sid = recording(h, tid, "CHANGE-1")
        wait = scan(h, tid, "CHANGE-2", "OUT-CHANGE")
        command(h, sid, tid, "ABORT", reason="实物移交")
        change = second | dict(source_version=2, event_id=key())
        change["packages"][0]["tracking_no"] = "OUT-NEW"
        assert post(crew["desk1"], "/v1/orders/events", change)["status"] == "APPLIED"
        assert accept(h, tid, wait, "CHANGE-2", 403)["code"] == "TRIAL_SCOPE"
        boss = crew["boss1"]
        current = get(boss, "/floor/handover?station=ST-03")
        result = post(
            boss,
            "/floor/handover",
            dict(
                station=SHIP, session_id=None, revision=current["revision"], reason="复核单号变更，移交实物"
            ),
        )
        assert result["cancelled"] == 1 and lane.usage(env, batch) == 1 and not lane.busy(env, SHIP)


def test_h08_metrics_arrival_backlog_shift_boundary_and_cancel(line):
    env, crew = line
    b = sale("-METRICS", tracking="OUT-METRICS")
    service = crew["desk1"]
    post(service, "/v1/orders/events", b)
    request = dict(
        read("02")["exchanges"][7]["body"],
        order_id=b["order_id"],
        return_id="R-pulse",
        external_return_no="EXT-pulse",
        event_id=key(),
        lines=[dict(package_line_id="L-METRICS", quantity=1)],
        expected_tracking=["IN-PULSE"],
        deadline_at=utc(now() + timedelta(minutes=54)),
    )
    batch = plan(orders=[b["order_id"]])
    assert not any(lane.metrics(env, batch).values())
    current = post(service, "/v1/returns", request, 201)
    result = lane.metrics(env, batch)
    assert result == dict(arrived=1, completed=0, pending=1, oldest_minutes=0, due_soon=1, overdue=0)
    boundary = utc(now())
    future = batch | dict(start=boundary)
    assert lane.metrics(env, future) == dict(result, arrived=0)
    cancel = dict(
        action="CANCEL",
        case_version=current["version"],
        reason="模拟取消售后",
        evidence_ids=[],
        eval_id=(current["latest_eval"] or {}).get("eval_id"),
    )
    post(service, "/v1/returns/R-pulse/reviews", cancel)
    assert lane.metrics(env, batch) == dict(result, completed=1, pending=0, due_soon=0)
    assert lane.metrics(env, batch | dict(end=boundary)) == result
    assert lane.metrics(env, future) == dict(result, arrived=0, completed=1, pending=0, due_soon=0)


def test_h08_original_command_replay_restart_counter_and_broken_ledger(tmp_path):
    batch = plan(limit=1)
    with locked(tmp_path):
        with Repository(tmp_path).live() as env, users(env) as (_, _, service, operator):
            order(service)
            lane.install(env, lambda *args: batch)
            ticket = issue(operator)["shift_ticket_id"]
            body = dict(
                command_id=key(),
                station_version=status(operator)["station_version"],
                shift_ticket_id=ticket,
                scan_value="OUT-0081",
                source="GUN",
                purpose="SHIPMENT",
                unreadable_reason=None,
                local_ticket_id="X-1",
            )
            first = post(operator, "/edge/v1/scans", body, 202)
            assert post(operator, "/edge/v1/scans", body, 202) == first
            sid = wait_recording(operator, first["session_id"])
            command(operator, sid, ticket, "ABORT", reason="重启前交接")
            assert lane.usage(env, batch) == 1
        with Repository(tmp_path).live() as env, users(env) as (_, _, _, operator):
            lane.install(env, lambda *args: batch)
            assert lane.usage(env, batch) == 1
            ticket = issue(operator)["shift_ticket_id"]
            assert scan(operator, ticket, "X-2", code=409)["code"] == "TRIAL_LIMIT"
            with pytest.raises(Problem, match="TRIAL_UNAVAILABLE"), transaction(env.edge) as c:
                c.execute(
                    "update session_meta set data=json_remove(data,'$.trial_id') where session_id=?", (sid,)
                )
                lane._count(c, batch)
            assert lane.usage(env, batch) == 1

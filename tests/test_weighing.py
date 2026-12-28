from copy import deepcopy

import pytest

TRACE = [2251, 2306, 2268, 2280, 2281, 2279, 2280, 2280, 2281, 2280, 2279, 2280, 2280]


def test_D10_parser_split_join_crc_and_overload():
    from edge.scale.parser import Parser, frame

    f = frame(1, "2.280", "kg")
    for i in range(len(f) + 1):
        p = Parser()
        assert (p.feed(f[:i]) + p.feed(f[i:]))[0].mg == 2280000
    p = Parser()
    assert [r.seq for r in p.feed(f + frame(2, "0.180", "kg"))] == [1, 2]
    assert p.feed(f.replace(b"2.28", b"1.28"))[0].error == "CRC"
    assert p.feed(frame(3, "90", mode="OL"))[0].error == "OVERLOAD"
    assert p.feed(frame(None, "130", mode="T"))[0].error == "HARDWARE_TARE"
    assert p.feed(frame(4, "-1"))[0].error
    assert p.feed(frame(5, "1.0002"))[0].error
    assert p.feed(frame(6, "1.4", "lb"))[0].error


def engine():
    from edge.scale.parser import Parser, frame
    from edge.scale.window import Window

    w = Window()
    p = Parser()

    def sample(i, value, t, mode="S"):
        return w.push(p.feed(frame(i, str(value), mode=mode))[0], t)

    sample(0, 0, 0)
    return w, sample


def test_D10_trace_and_unlock():
    w, t = engine()
    for i, v in enumerate(TRACE + [2300] * 3, 1):
        event = t(i, v, i * 100)
        assert event == {13: "LOCK", 16: "REVOKE"}.get(i, "SAMPLE")
        assert w.lock == (2280000 if i in (13, 14, 15) else None)
    assert w.epoch == 2


@pytest.mark.parametrize("kind", ["duplicate", "batch", "break", "unstable", "nostatus", "overload"])
def test_D10_no_invalid_lock(kind):
    w, t = engine()
    for i in range(1, 11):
        mode = (
            {"unstable": "U", "overload": "OL", "nostatus": "?"}[kind]
            if kind in ("unstable", "overload", "nostatus") and i == 6
            else "S"
        )
        at = i * 3 if kind == "batch" else i * 100 + (600 if kind == "break" and i > 7 else 0)
        t(1 if kind == "duplicate" else i, 2280, at, mode)
    assert w.lock is None
    w.reset()
    for i in range(10):
        t(None, 2280, 3000 + 100 * i)
    assert w.lock is None
    t(None, 0, 4000)
    for i in range(10):
        t(None, 2280 + i % 2, 4100 + 100 * i)
    assert w.lock == 2281000


def test_D10_disconnect_requires_zero():
    w, t = engine()
    for i in range(1, 11):
        t(i, 2280, 100 * i)
    assert w.lock
    w.reset()
    assert not w.lock
    for i in range(1, 11):
        t(i, 2280, 2000 + 100 * i)
    assert not w.lock


def test_D11_decimal_and_unknown():
    from core.common import Problem
    from edge.tare import mg, net

    assert mg("0.001") == 1 and mg("180.125") == 180125
    assert net(2280000, 180000, 300000, 0) == 1800000
    assert net(2280000, 180000, None, 0) is None
    assert net(2280000, 180000, 0, 0) == 2100000
    for bad in ["-1", "0.0002", "NaN", "1e3", "30001", True]:
        with pytest.raises(Problem):
            mg(bad)
    with pytest.raises(Problem):
        net(10, 30, 0, 0)
    with pytest.raises(Problem):
        net(10, 10, 0, 0)


def test_D11_validate_server_trace():
    from core.common import Problem
    from core.weight import check
    from lab.replay import Tape

    w = deepcopy(Tape().steps[1]["body"]["manifest"]["weight"])
    assert check(w)["net_g"] == 1800
    assert check(dict(w, lock_seq=None))["disposition"] == "MANUAL_REVIEW"
    for obj in (
        dict(w, net_weight_g=1500),
        dict(w, ice_g=None),
        dict(w, lock_seq=400),
        dict(w, tare_source="UNKNOWN"),
    ):
        with pytest.raises(Problem) as e:
            check(obj)
        assert e.value.status == 422


def test_D11_invalidated_lock_does_not_pass_server():
    from core.common import Problem
    from core.weight import check
    from lab.replay import Tape

    body = deepcopy(Tape().steps[1]["body"]["manifest"]["weight"])
    pts = body["weighing_trace_json"]
    for _ in range(3):
        last = pts[-1]
        pts.append(
            dict(
                last,
                seq=last["seq"] + 1,
                device_seq=last["device_seq"] + 1,
                mono_ms=last["mono_ms"] + 100,
                ts_ms=last["ts_ms"] + 100,
                weight_g=2300,
                stable=False,
            )
        )
    with pytest.raises(Problem):
        check(body)


def test_D11_zero_net_confirmation_and_precision():
    from core.common import validate
    from edge.tare import net
    from tests.test_service import key

    assert net(180000, 180000, 0, 0, confirmed_empty=True) == 0
    validate(
        "sessionCommandBody",
        dict(
            command_id=key(),
            session_version=2,
            controller_epoch=1,
            shift_ticket_id=key(),
            action="SET_TARE",
            packaging_g=180.123,
            ice_g=33.333,
            other_tare_g=0.001,
            tare_record_id="T",
        ),
    )


def test_D11_missing_device_flag_requires_review():
    from core.weight import check
    from lab.replay import Tape

    w = deepcopy(Tape().steps[1]["body"]["manifest"]["weight"])
    for p in w["weighing_trace_json"]:
        p["device_stable"] = None
    assert check(w)["disposition"] == "MANUAL_REVIEW"
    for p in w["weighing_trace_json"]:
        p["device_stable"] = True
    assert check(w) == {"net_g": 1800, "disposition": "OK"}

import pytest

from lab.replay import read


def sample(net=1717, **options):
    from core.rules.weight import compare

    rule = dict(read("03")["weight_rule"], approved=True)
    params = dict(
        outbound=1800,
        returned=net,
        hours=72,
        category="BERRY",
        band="DEMO_COOL",
        ice=True,
        scope="FULL",
        clock=True,
        complete=True,
        rules=[rule],
    )
    return compare(**{**params, **options})


@pytest.mark.parametrize("net,delta,points", [(1718, 82, 0), (1717, 83, 25), (1820, 0, 0), (1750, 50, 0)])
def test_D23_exact_weight(net, delta, points):
    result = sample(net)
    assert result["threshold"] == 82 and result["delta"] == delta and result["points"] == points
    assert result["signed"] == 1800 - net
    assert sample(net, rules=[read("03")["weight_rule"]])["points"] == 0


@pytest.mark.parametrize(
    "net,changes",
    [
        (None, {}),
        (0, {}),
        (940, {"scope": "PARTIAL"}),
        (1750, {"complete": False}),
        (1717, {"clock": False}),
        (1717, {"band": None}),
        (1717, {"hours": 96}),
        (1717, {"rules": []}),
    ],
)
def test_D23_stop_conditions(net, changes):
    assert sample(net, **changes)["threshold"] is None
    assert sample(net, **changes)["points"] == 0


@pytest.mark.parametrize(
    "points,want",
    [
        (0, "AUTO_APPROVE"),
        (24, "AUTO_APPROVE"),
        (25, "MANUAL_REVIEW"),
        (59, "MANUAL_REVIEW"),
        (60, "INSPECT_FIRST"),
        (100, "INSPECT_FIRST"),
        (120, "INSPECT_FIRST"),
    ],
)
def test_D23_score_boundaries(points, want):
    from core.rules.evaluate import band

    assert band(points, [], True) == (min(points, 100), want)
    assert band(points, ["MISSING"], True)[1] == "MANUAL_REVIEW"
    if points >= 60:
        assert band(points, [], False)[1] == "MANUAL_REVIEW"


def test_D23_groups():
    assert sample(hours=48)["points"] == 25
    rule = dict(read("03")["weight_rule"], approved=True)
    assert sample(rules=[rule, rule])["threshold"] is None
    assert sample(0)["delta"] == 1800
    assert sample(1750, scope="REFUND_ONLY")["delta"] is None


def test_D23_ten_rows():
    import csv
    from pathlib import Path

    from core.rules.evaluate import band
    from tests.traces24 import save

    with (Path(__file__).parent / "fixtures/net-replay.csv").open(encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    assert [r["场景"] for r in rows] == ["W" + str(i) for i in range(1, 11)]
    results = []
    for i, r in enumerate(rows, 1):

        def number(k, r=r):
            return int(r[k]) if r[k].isdigit() else None

        net = number("退回净重 g")
        parts = [number(k) for k in ("退回毛重 g", "退回包材 g", "退回冰袋 g")]
        if None not in parts:
            assert net == parts[0] - parts[1] - parts[2]
        w = sample(
            net,
            scope={7: "PARTIAL", 8: "REFUND_ONLY"}.get(i, "FULL"),
            rules=[dict(read("03")["weight_rule"], approved=i != 3)],
            complete=i != 10,
        )
        assert (w["threshold"], w["delta"], w["points"]) == (
            number("阈值 g"),
            number("减少量 g"),
            25 if i == 5 else 0,
        )
        assert w["outcome"] == {
            2: "MISSING",
            3: "UNAPPROVED",
            7: "NOT_APPLICABLE",
            8: "NOT_APPLICABLE",
            9: "MISSING",
            10: "MISSING",
        }.get(i, "CHECKED")
        if i == 6:
            assert w["signed"] == -20
        results.append(dict(scenario=r["场景"], net=net, **w))
    save("weights", results)
    save(
        "bands",
        [
            dict(
                raw=n,
                eligible=band(n, [], True),
                missing=band(n, ["MISSING"], True),
                after_arrival=band(n, [], False),
            )
            for n in (0, 24, 25, 59, 60, 100, 120)
        ],
    )

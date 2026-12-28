"""Actual HTTP intake and four independent signed export reproductions."""

from types import SimpleNamespace

import pytest

from core.common import Problem
from pilot.continuity_samples import SCENARIOS, category, rehearse
from pilot.persist_service import Repository, locked
from pilot.verify_report import verify
from tests.continuity_flow import STATE, find, request, save
from tests.h06_examples import examples
from tests.identity_floor import get
from tests.storage_service import REASON, action, users


def test_h06_four_cases_to_export_in_one_isolated_rebuild(tmp_path):
    home = tmp_path / "home"
    with locked(home):
        repo = Repository(home, tmp_path / "backup", witness_root=tmp_path / "witness")
        with repo.live() as env, users(env) as crew:
            a, b, _, _ = crew
            jobs = examples(env, crew)
            assert set(jobs) == set(SCENARIOS) and len(set(jobs.values())) == 4
            state = get(a, STATE)
            point = action(a, "backup")["backups"][0]["id"]
            a.timeout = 120
            check = find(request(a, "inspect", point), point)
            assert check["consistent"] and check["current"] and check["anchored"]
            assert check["counts"]["receipts"] == 5 and check["counts"]["exports"] == 4
            for item in check["scenarios"]:
                assert item["candidates"] == 1 and item["status"] == "READY", check["scenarios"]
                assert item["export_id"] == jobs[item["kind"]]
                assert len(item["snapshot_sha256"]) == 64
            assert not check["differences"] and not check["lost_receipts"]
            assert len(list(env.exports.root.iterdir())) == 4
            assert get(a, STATE)["active"] == state["active"]
            request(b, "review", point, run_id=check["run_id"], reason=REASON)
            packet = request(a, "report", point, run_id=check["run_id"])
            assert verify(packet, state["fingerprint"]) == packet["sha256"]
            save("scenarios.json", packet)
            save("scenarios-pin.json", dict(fingerprint=state["fingerprint"]))


@pytest.mark.parametrize(
    "versions,corrected,kind,expected",
    [
        (1, False, "RETURN_REFUND", "normal"),
        (1, False, "REFUND_ONLY", "refund"),
        (2, False, "REFUND_ONLY", "history"),
        (2, True, "REFUND_ONLY", "corrected"),
        (1, True, "RETURN_REFUND", "corrected"),
    ],
)
def test_h06_distinct_business_scenarios(versions, corrected, kind, expected):
    assert (
        category(
            {"orders": {"o": {"versions": list(range(versions))}}},
            dict(order_id="o", kind=kind),
            [dict(corrected=corrected)],
        )
        == expected
    )


def test_h06_never_render_on_live():
    with pytest.raises(Problem, match="NOT_ISOLATED"):
        rehearse(SimpleNamespace(restored=False), {}, {}, True)

"""WH1 role permissions, receipt reconciliation and payload measurements."""

import json
import os
import sqlite3
from pathlib import Path
from statistics import median
from time import perf_counter

import pytest

from pilot import handoff
from tests.workbench_handoff import ACTORS, PATH, action, hand, headers, view
from tests.workbench_handoff import inbox as inbox


@pytest.mark.parametrize("desk", ACTORS)
def test_count_never_reads_subjects(inbox, monkeypatch, desk):
    full = view(inbox, desk)

    def blocked(*a, **kw):
        raise AssertionError("Full subject lookup on badge path")

    monkeypatch.setattr(handoff, "subjects", blocked)
    assert view(inbox, desk, brief=True) == dict(desk=desk, pending=full["pending"], simulated=True)


@pytest.mark.parametrize(
    ("desk", "who", "code"),
    [
        ("manage", "service", 403),
        ("risk", "returns", 403),
        ("returns", "shipping", 403),
        ("shipping", "risk", 403),
        ("fake", "service", 422),
    ],
)
def test_badge_scope(inbox, desk, who, code):
    assert (
        inbox[1].get(PATH, headers=headers(inbox, who), params=dict(desk=desk, brief=1)).status_code == code
    )


@pytest.mark.parametrize("query", ["a" * 161, "\0", "ref\0post"])
def test_trail_bad_filter(inbox, query):
    assert (
        inbox[1]
        .get(PATH, headers=headers(inbox, "service"), params=dict(desk="service", ref_filter=query))
        .status_code
        == 422
    )


def test_read_snapshot_during_writer(inbox):
    with handoff.database(inbox[0]) as writer:
        writer.execute("insert into slip(id,target,ref) values('unsaved','manage','obscured')")
        assert view(inbox, "manage", ref_filter="obscured")["items"] == []
        writer.rollback()


def test_query_only(inbox):
    with handoff.database(inbox[0], readonly=True) as db, pytest.raises(sqlite3.OperationalError):
        db.execute("delete from slip where 1=0")


def test_pre_filter_before_inspection_page(inbox):
    assert view(inbox, "returns", q="Rf")["subjects"] == []
    assert view(inbox, "service", q="Rf")["subjects"][0]["kind"] == "REFUND_ONLY"


def test_oldest_receipt_returns_to_first_page(inbox):
    sent = [action(inbox, "shipping", **hand(f"Obatch{i:02}", "service")) for i in range(24)]
    assert view(inbox, "service", brief=True)["pending"] == 24
    assert len(view(inbox, "service", page=1)["items"]) == 4
    for slip in reversed(sent):
        action(inbox, "service", action="RECEIVE", id=slip["id"])
    assert view(inbox, "service", box="history")["items"][0]["id"] == sent[0]["id"]
    assert view(inbox, "service", brief=True)["pending"] == 0


@pytest.mark.parametrize("pattern", ["%", "_", "Oprivate", "' or 1=1", "Obatch00"])
def test_history_filter_is_literal_and_scoped(inbox, pattern):
    entry = action(inbox, "shipping", **hand("Obatch00", "manage"))
    assert view(inbox, "risk", ref_filter=pattern)["items"] == []
    matches = view(inbox, "manage", ref_filter=pattern.upper())["items"]
    assert [s["id"] for s in matches] == ([entry["id"]] if pattern == "Obatch00" else [])


def test_payload_samples(inbox):
    for i in range(24):
        action(inbox, "shipping", **hand(f"Obatch{i:02}", "manage"))
    stats = {"full": [], "brief": []}
    sizes = {}
    for i in range(21):
        for kind in ["full", "brief"] if i % 2 else ["brief", "full"]:
            started = perf_counter()
            resp = inbox[1].get(
                PATH,
                headers=headers(inbox, "manage"),
                params={"desk": "manage", "brief": int(kind == "brief")},
            )
            elapsed = round((perf_counter() - started) * 1000, 3)
            resp.raise_for_status()
            assert resp.json()["pending"] == 24
            sizes[kind] = len(resp.content)
            if i:
                stats[kind].append(elapsed)
    assert sizes["brief"] * 30 < sizes["full"]
    if os.getenv("WH_REPORT"):
        out = Path(os.environ["WH_REPORT"])
        out.mkdir(exist_ok=True, parents=True)
        (out / "badge.json").write_text(
            json.dumps(
                dict(
                    decoded_bytes=sizes,
                    samples_ms=stats,
                    median_ms={k: median(v) for k, v in stats.items()},
                    unreceived=24,
                ),
                indent=2,
            ),
            "utf8",
        )

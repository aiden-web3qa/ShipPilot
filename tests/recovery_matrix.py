"""Supplemental isolated recovery test for representative business records."""

import psycopg

from lab.cluster import temporary
from ops.reconcile import backup, ledger, restore
from tests.test_delivery30 import complete
from tests.test_service import key, order, push
from tests.test_workflow24 import get, post, shipment
from tests.test_workflow24 import warehouse as warehouse
from tests.traces30 import save
from worker.anchor import anchor_once


def test_recovery_business_records(warehouse, tmp_path):
    env, h = warehouse
    _, req, _ = complete(warehouse)
    original = req["evidence_ids"][0]
    other, _, _ = shipment(warehouse)
    signed = get(warehouse, "evidence/" + other)["receipt"]["body"]["receipt_id"]
    new = order("correct30")
    assert push(h, env, new).json()["status"] == "APPLIED"
    change = dict(
        evidence_version=2,
        from_mapping_version=1,
        to_order_id=new["order_id"],
        to_package_id=new["packages"][0]["package_id"],
        to_return_id=None,
        reason="模拟核对错绑",
    )
    task = post(warehouse, "evidence/" + other + "/binding-requests", change, "lead", 201)
    post(
        warehouse,
        "binding-requests/" + task["binding_request_id"] + "/resolution",
        dict(request_version=1, expected_evidence_version=2, action="ACCEPT", reason="模拟确认"),
        "both",
    )
    old = order("history30", tracking="OLD-30")
    assert push(h, env, old).json()["status"] == "APPLIED"
    changed = order("history30", tracking="NEW-30")
    changed.update(event_id=key(), source_version=2, occurred_at="2026-11-30T11:00:00.000Z")
    assert push(h, env, changed).json()["status"] == "APPLIED"
    anchor_once(env.dsns["anchor"], "DEMO", env.vault, env.anchor_sign)
    snap = tmp_path / "snapshot"
    book = tmp_path / "newer"
    backup(env, snap)
    ledger(env, book)
    with temporary() as target:
        report = restore(snap, book, env.anchor_sign.public_key(), target, tmp_path / "isolated")
        assert report["head_agrees"] and not report["differences"] and not report["unresolved"]
        assert report["receipts"] == 2 and report["checked"] == 14
        with psycopg.connect(target) as c:
            c.execute("set transaction read only")
            c.execute("set local search_path=ship_p1,pg_catalog")
            normal = c.execute(
                "select integrity,mapping_version from evidence where evidence_id=%s", (original,)
            ).fetchone()
            assert normal == ("VERIFIED", 1)
            kind = c.execute("select kind from return_case where return_id='R-01'").fetchone()[0]
            assert kind == "REFUND_ONLY"
            mapping = c.execute(
                "select mapping_version,ended_at is null from binding where evidence_id=%s order by mapping_version",
                (other,),
            ).fetchall()
            assert mapping == [(1, False), (2, True)]
            assert (
                c.execute(
                    "select order_id from binding where evidence_id=%s and mapping_version=2", (other,)
                ).fetchone()[0]
                == new["order_id"]
            )
            assert (
                c.execute("select receipt_id::text from receipt where evidence_id=%s", (other,)).fetchone()[
                    0
                ]
                == signed
            )
            versions = c.execute(
                "select version,snapshot from order_history where order_id=%s order by version",
                (old["order_id"],),
            ).fetchall()
            assert [v for v, _ in versions] == [1, 2] and [
                row["packages"][0]["tracking_no"] for v, row in versions
            ] == ["OLD-30", "NEW-30"]
            report.update(
                normal=normal, kind=kind, mapping=mapping, same_receipt=True, order_history=[1, 2]
            )
            save("business-recovery.json", report)

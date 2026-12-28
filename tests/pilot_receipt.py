"""Reference-only submission and withdrawal at the isolated H05 recipient."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime
from pathlib import Path

import pytest
import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from core.common import Problem, digest
from pilot import desk
from pilot.receipt import Receiver, exercise, verify_ack
from worker.bundle import verify


@pytest.fixture(scope="module")
def approved():
    package = desk.checked("package")
    public = Ed25519PublicKey.from_public_bytes(bytes.fromhex(desk.checked("key").decode().strip()))
    m = verify(package, public)
    return dict(
        recipient="SIM-DESK",
        snapshot=m["snapshot_id"],
        files=[dict(name=f["name"], sha256=f["sha256"]) for f in m["files"]],
    )


def test_H05_receipt_and_correction(approved):
    before = deepcopy(approved)
    results = {}
    for case in ("NORMAL", "WRONG_HASH", "WRONG_TARGET", "REVOKED", "WRONG_RECEIPT"):
        entry = exercise(approved, case)
        results[case] = entry
        assert approved == before and entry["approval_digest"] == digest(approved)
        assert entry["simulated"] and entry["revoked"] and entry["replay_blocked"]
        assert json.loads(rfc8785.dumps(entry)) == entry
        if case == "NORMAL":
            assert entry["passed"] and entry["replay_same"] and entry["receipt_verified"]
            assert entry["received_digest"] == entry["approval_digest"]
            assert entry["receipt_count"] == entry["correction_count"] == 1
            assert entry["reference"] == entry["correction_of"] != entry["correction"]
            assert datetime.fromisoformat(entry["corrected_at"]) >= datetime.fromisoformat(
                entry["received_at"]
            )
            assert not entry["needs_reconciliation"]
        else:
            assert not entry["passed"] and not entry["receipt_verified"]
            assert entry["reason"] == case and entry["reference"] is None and entry["correction"] is None
            assert entry["receipt_count"] == int(case == "WRONG_RECEIPT")
            assert entry["needs_reconciliation"] == (case == "WRONG_RECEIPT")
            assert entry["correction_count"] == 0
    if root := os.getenv("PILOT_REPORT"):
        folder = Path(root) / "receipt"
        folder.mkdir(exist_ok=True, parents=True)
        (folder / "scenarios.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), "utf8")


def test_H05_revocation_wins_over_cached_receipt(approved):
    target = Receiver(approved)
    with ThreadPoolExecutor(max_workers=4) as pool:
        copies = list(pool.map(lambda _: target.register(approved, "same-key"), range(8)))
    assert all(item == copies[0] for item in copies)
    original = verify_ack(target.public, copies[0], approved, "same-key")
    copies[0]["ack"]["reference"] = "OTHER"
    assert copies[1] == target.register(approved, "same-key")
    with pytest.raises(Problem, match="ALREADY_REGISTERED"):
        target.register(approved, "new-key")
    with pytest.raises(Problem, match="ACTIVE_APPROVAL"):
        target.retract(original, "fix")
    target.revoke()
    for key in ("same-key", "new-key"):
        with pytest.raises(Problem, match="REVOKED"):
            target.register(approved, key)
    with pytest.raises(Problem, match="NO_MATCH"):
        target.retract("OTHER", "fix")
    with pytest.raises(Problem, match="KEY_REUSE"):
        target.retract(original, "same-key")
    ack = target.retract(original, "fix")
    assert ack == target.retract(original, "fix")
    assert verify_ack(target.public, ack, approved, "fix", original).startswith("ACK-")
    with pytest.raises(Problem, match="ALREADY_CORRECTED"):
        target.retract(original, "new-fix")
    assert target.audit() == dict(revoked=True, receipt_count=1, correction_count=1)


def test_H05_check_signature_and_original_request(approved):
    target = Receiver(approved)
    packet = target.register(approved, "approved")
    wrong = deepcopy(packet)
    wrong["ack"]["snapshot"] = "other"
    for public, body, expected, key, prior in [
        (Receiver(approved).public, packet, approved, "approved", None),
        (target.public, wrong, approved, "approved", None),
        (target.public, packet, approved, "wrong", None),
        (target.public, packet, dict(approved, snapshot="other"), "approved", None),
        (target.public, packet, approved, "approved", "different-receipt"),
    ]:
        with pytest.raises(Problem, match="WRONG_RECEIPT"):
            verify_ack(public, body, expected, key, prior)


def test_H05_block_changes_before_replay(approved):
    target = Receiver(approved)
    original = target.register(approved, "fixed")
    first = approved["files"][0]
    for payload, issue in (
        (dict(approved, recipient="OTHER"), "WRONG_TARGET"),
        (dict(approved, snapshot="new"), "STALE_SNAPSHOT"),
        (dict(approved, files=approved["files"][:-1]), "WRONG_HASH"),
        (dict(approved, files=[first, first]), "ATTACHMENT"),
        (dict(approved, files=[dict(first, name="private.jpg")]), "ATTACHMENT"),
        (dict(approved, files=[dict(first, bytes="unapproved")]), "ATTACHMENT"),
        (dict(approved, secret="extra"), "RECEIPT_FIELDS"),
    ):
        with pytest.raises(Problem, match=issue):
            target.register(payload, "fixed")
    assert target.register(approved, "fixed") == original
    with pytest.raises(Problem, match="BAD_SCENARIO"):
        exercise(approved, "PUBLISH")

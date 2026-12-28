"""H06 item identities, independent physical checks, and equal-count cross-link detection."""

import json
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta

import httpx
import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core.common import Problem, now, utc
from lab.replay import read
from lab.server import serve
from pilot.continuity_inventory import KINDS, diff, inventory
from pilot.persist_service import open_generation
from tests.test_delivery30 import complete, export
from tests.test_pipeline import make_session, submit
from tests.test_returns import create
from tests.test_workflow24 import post


@pytest.fixture(scope="module")
def pair(tmp_path_factory):
    folder = tmp_path_factory.mktemp("h06-warehouse") / "模拟 对账"
    with (
        open_generation(folder, b"W" * 32, "mock-warehouse-local", fresh=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=60) as h,
    ):
        line = (env, h)
        post(line, "orders/events", read("02")["exchanges"][0]["body"], "adapter")
        _, req, _ = complete(line)
        dispatch = export(line, req)
        assert dispatch["status"] == "READY"
        out = req["evidence_ids"][0]
        b = create("Q6", h, env)
        post(
            line,
            "returns",
            dict(b, expected_tracking=["IN-9016"], deadline_at=utc(now() + timedelta(days=1))),
            "adapter",
            201,
        )
        inc = make_session(env, h, station="RC-02", label="RC-H06", unpack=True)
        submit(env, h, inc)
        pending = make_session(env, h, label="PENDING-H06")
        held = post(
            line,
            "evidence/" + out + "/holds",
            dict(
                expected_version=2,
                action="HOLD",
                reason="模拟冻结事项",
                review_at=utc(now() + timedelta(days=1)),
                hold_id=None,
            ),
            "both",
        )
        post(
            line,
            "exports/" + dispatch["export_id"] + "/revocations",
            dict(export_version=dispatch["version"], reason="演练撤销"),
            "lead",
        )
        baseline = inventory(env)
        assert not diff(baseline, baseline)
        assert baseline["holds"][held["hold_id"]]["active"]
        assert baseline["exports"][dispatch["export_id"]]["revoked"]
        assert baseline["evidence"][inc]["order_id"] != baseline["evidence"][out]["order_id"]
        assert pending not in baseline["evidence"]
    with open_generation(folder, b"W" * 32, "mock-warehouse-local") as env:
        yield env, baseline


def test_h06_inventory_unchanged_after_boot(pair):
    env, baseline = pair
    encoded = json.dumps(baseline, ensure_ascii=False, allow_nan=False)
    assert all(
        secret not in encoded
        for secret in (
            "IN-9016",
            "OUT-0081",
            "模拟冻结事项",
            "演练撤销",
            "actor_id",
            "signature_b64",
            "local_ticket_id",
            "operator_id",
            "external_order_no",
            "mock-warehouse-local",
            env.session,
        )
    )
    assert not diff(json.loads(encoded), inventory(env))
    assert set(baseline) == set(KINDS)
    assert len(baseline["orders"]) == len(baseline["cases"]) == len(baseline["receipts"]) == 2
    assert {e["purpose"] for e in baseline["evidence"].values()} == {"SHIPMENT", "RETURN"}
    assert len(baseline["edge"]) == 3
    assert sum(r["verified"] for r in baseline["edge"].values()) == 2


def test_h06_item_identity_includes_session_and_public_key(pair):
    _, baseline = pair
    for rid, receipt in baseline["receipts"].items():
        record = baseline["evidence"][receipt["evidence_id"]]
        edge = baseline["edge"][record["session_id"]]
        assert record["receipt_id"] == rid == edge["receipt_id"]
        assert record["manifest_sha256"] == receipt["manifest_sha256"] == edge["manifest_sha256"]
        assert record["purpose"] == edge["purpose"]
        assert record["station"] == receipt["station"] == edge["station"]
        assert len(receipt["fingerprint"]) == 64 and receipt["key_id"]


@contextmanager
def altered(path):
    previous = path.read_bytes()
    try:
        yield previous
    finally:
        path.write_bytes(previous)


@pytest.mark.parametrize("change", ["equal-size", "missing", "short", "long"])
def test_h06_changed_source_bytes(pair, change):
    env, baseline = pair
    aid, obj = next(iter(baseline["assets"].items()))
    path = env.storage.path(obj["object_ref"], obj["version_id"])
    with altered(path) as data:
        if change == "missing":
            path.unlink()
        elif change == "short":
            path.write_bytes(data[:-1])
        elif change == "long":
            path.write_bytes(data + b"!")
        else:
            path.write_bytes(bytes([data[0] ^ 1]) + data[1:])
        differences = diff(baseline, inventory(env))
    assert differences == [
        dict(kind="assets", id=aid, issue="CORRUPT", evidence_id=obj["evidence_id"], station=obj["station"])
    ]


def test_h06_crossed_object_references_equal_counts(pair):
    env, baseline = pair
    samples = [r for r in baseline["assets"].values() if r["seq"] == 1]
    assert len(samples) == 2

    def update(swapped):
        with psycopg.connect(env.owner) as c:
            for src, dest in zip(samples, samples[::-1] if swapped else samples, strict=True):
                c.execute(
                    "update ship_p1.asset set object_ref=%s,version_id=%s where asset_id=%s",
                    (dest["object_ref"], dest["version_id"], src["asset_id"]),
                )

    try:
        update(True)
        actual = inventory(env)
        assert {k: len(v) for k, v in baseline.items()} == {k: len(v) for k, v in actual.items()}
        errors = diff(baseline, actual)
    finally:
        update(False)
    assert {d["id"] for d in errors if d["kind"] == "assets"} == {s["asset_id"] for s in samples}
    assert {d["station"] for d in errors} == {"ST-03", "RC-02"}
    assert {d["evidence_id"] for d in errors} == set(baseline["evidence"])
    assert {d["id"] for d in errors if d["kind"] == "receipts"} == set(baseline["receipts"])


@pytest.mark.parametrize("ext", ["zip", "pdf", "png"])
def test_h06_package_corruption_after_revoke(pair, ext):
    env, baseline = pair
    ident, entry = next(iter(baseline["exports"].items()))
    path = env.exports.root / entry["output_ref"] / ("archive." + ext)
    with altered(path) as data:
        path.write_bytes(data[:-2])
        errors = diff(baseline, inventory(env))
    assert len(errors) == 1 and errors[0]["kind"] == "exports"
    assert errors[0]["id"] == ident and errors[0]["issue"] == "CORRUPT"


def test_h06_station_object_cannot_be_replaced_by_the_cloud_copy(pair):
    env, baseline = pair
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(env.edge)) as db:
        sid, path = (
            db.execute("""select session_id,rel_path from local_session join local_asset using(tenant,evidence_id)
          join transfer using(tenant,evidence_id) where transfer.state='VERIFIED' limit 1""").fetchone()
        )
    with altered(env.root / path) as data:
        (env.root / path).write_bytes(data[1:])
        errors = diff(baseline, inventory(env))
    assert len(errors) == 1 and errors[0]["kind"] == "edge"
    assert errors[0]["id"] == sid and errors[0]["issue"] == "CORRUPT"


@pytest.mark.parametrize("missing", [True, False])
def test_h06_wrong_verification_key(pair, monkeypatch, missing):
    env, baseline = pair
    key_id = next(iter(env.keys))
    if missing:
        monkeypatch.delitem(env.keys, key_id)
    else:
        monkeypatch.setitem(env.keys, key_id, Ed25519PrivateKey.generate().public_key())
    errors = diff(baseline, inventory(env))
    assert {d["id"] for d in errors if d["kind"] == "receipts"} == set(baseline["receipts"])
    assert {d["station"] for d in errors if d["kind"] == "edge"} == {"ST-03", "RC-02"}


@pytest.mark.parametrize("group", KINDS)
def test_h06_no_offset_for_missing_and_unexpected(pair, group):
    _, expected = pair
    actual = deepcopy(expected)
    ident = next(iter(actual[group]))
    actual[group]["different"] = actual[group].pop(ident)
    assert len(expected[group]) == len(actual[group])
    assert {(d["id"], d["issue"]) for d in diff(expected, actual)} == {
        (ident, "MISSING"),
        ("different", "EXTRA"),
    }


@pytest.mark.parametrize(
    ("group", "field"),
    [
        ("orders", "version"),
        ("orders", "sha256"),
        ("cases", "order_id"),
        ("cases", "version"),
        ("evidence", "session_id"),
        ("evidence", "order_id"),
        ("evidence", "mapping_version"),
        ("evidence", "purpose"),
        ("evidence", "station"),
        ("evidence", "binding_status"),
        ("receipts", "fingerprint"),
        ("receipts", "manifest_sha256"),
        ("assets", "evidence_id"),
        ("assets", "version_id"),
        ("assets", "object_ref"),
        ("assets", "sha256"),
        ("exports", "revoked"),
        ("holds", "active"),
        ("edge", "manifest_sha256"),
        ("edge", "released"),
    ],
)
def test_h06_all_item_fields_compared(pair, group, field):
    _, expected = pair
    actual = deepcopy(expected)
    ident, row = next(iter(actual[group].items()))
    row[field] = None
    assert diff(expected, actual) == [
        dict(
            kind=group,
            id=ident,
            issue="CHANGED",
            evidence_id=expected[group][ident]["evidence_id"],
            station=expected[group][ident]["station"],
        )
    ]


@pytest.mark.parametrize("malformed", [{}, None, [], {"orders": {}}, {"assets": {"a": "bad"}}])
def test_h06_missing_groups_cannot_pass(malformed):
    with pytest.raises(Problem, match="INVENTORY_FORMAT"):
        diff(malformed, malformed)


@pytest.mark.parametrize("mode", ["PREVIEW_ONLY", "READY", "REVOKED"])
def test_h06_preview_without_archive_or_damaged_ready_output(pair, mode):
    from pilot.persist_check import crosscheck

    env, baseline = pair
    job, entry = next(iter(baseline["exports"].items()))
    path = env.exports.root / entry["output_ref"] / "archive.zip"

    def transition(state, sha):
        with psycopg.connect(env.owner) as c:
            c.execute(
                "update ship_p1.export_job set status=%s, zip_sha256=%s where export_id=%s",
                (state, sha, job),
            )

    saved = path.read_bytes()
    try:
        transition(mode, None if mode != "READY" else entry["zip_sha256"])
        path.unlink()
        assert inventory(env)["exports"][job]["corrupt"] == (mode == "READY")
        if mode == "READY":
            with pytest.raises(Problem, match="OBJECT_UNAVAILABLE"):
                crosscheck(env)
        else:
            assert crosscheck(env)["receipts"] == 2
    finally:
        path.write_bytes(saved)
        transition(entry["status"], entry["zip_sha256"])
    assert not diff(baseline, inventory(env))


def test_h06_replayed_hold_details_keep_equal_hashes(pair):
    env, baseline = pair
    from core.common import digest

    with psycopg.connect(env.owner) as c:
        row = c.execute(
            "select hold_id,actor_id,reason from ship_p1.hold where released_at is null limit 1"
        ).fetchone()

    assert row is not None
    hid, actor, reason = row

    def alter(who, detail):
        with psycopg.connect(env.owner) as db:
            db.execute("update ship_p1.hold set actor_id=%s,reason=%s where hold_id=%s", (who, detail, hid))

    try:
        alter("replay:system", digest([actor, reason]))
        assert not diff(baseline, inventory(env))
        alter("replay:system", digest([actor, "changed"]))
        assert diff(baseline, inventory(env))[0]["kind"] == "holds"
    finally:
        alter(actor, reason)

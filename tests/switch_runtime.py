"""H07 signed local releases, compatibility and probes against actual test storage."""

import json
import shutil
import sqlite3
from contextlib import closing
from copy import deepcopy
from hashlib import sha256
from itertools import product
from types import SimpleNamespace

import pytest

from core.common import Problem
from phase3.timeproof_legacy import old_station
from pilot import switch_runtime as rt
from pilot.persist_service import Repository, locked
from tests.storage_service import capture, order, users

PAIRS = list(product(rt.VERSIONS, repeat=3))


def versions(service, shipping, receiving):
    return {"service": service, "ST-03": shipping, "RC-02": receiving}


def row(site="ST-03", state="SEALED", signed=True, frozen=False):
    return dict(
        station=site,
        state=state,
        verified=signed,
        frozen=frozen,
        parts=[dict(size=12), dict(size=80)] if state == "SEALED" else [],
    )


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    root = tmp_path_factory.mktemp("h07-releases")
    home = root / "主库"
    with locked(home):
        repo = Repository(home)
        with repo.live() as env, users(env) as (admin, _, service, sender):
            order(service)
            record = capture(sender, admin)
            with closing(sqlite3.connect(env.edge.resolve().as_uri() + "?mode=ro", uri=True)) as c:
                raw, checksum = c.execute(
                    "select body,sha256 from sealed_manifest where evidence_id=?", (record["id"],)
                ).fetchone()
            yield env, record, raw, checksum


@pytest.mark.parametrize("service,shipping,receiving", PAIRS)
def test_h07_application_probe_per_supported_combination(store, service, shipping, receiving):
    env, record, raw, checksum = store
    target = versions(service, shipping, receiving)
    state = rt.probe(env, target)
    assert state["ok"] and state["sealed"] == 1 and state["legacy_verified"]
    assert state["pg"] == 13 and state["queue"] == 12
    assert [i["target"] for i in state["components"]] == list(rt.TARGETS)
    assert all(
        i["version"] == target[i["target"]]
        and len(i["sha256"]) == 64
        and i["signer"] == rt.SIGNER
        and i["manifests"] == ["1.0", "1.1"]
        and i["ok"]
        for i in state["components"]
    )
    manifest = json.loads(raw)
    rt.check_transfer(
        target, record["station"], manifest, raw=raw, checksum=checksum, evidence_id=record["id"]
    )
    result = rt.archive(target, record["station"], dict(rows=[record]))
    assert result["rows"][0]["receipt"] == record["receipt"]
    assert ("summary" in result) == (service == shipping == "v2")
    assert sha256(raw).hexdigest() == checksum and json.loads(raw) == manifest


def test_h07_old_reader_cannot_reinterpret_unknown_queue(store, monkeypatch):
    env, *_ = store
    monkeypatch.setattr(rt, "_edge", lambda _: (99, 0))
    with pytest.raises(Problem, match="SWITCH_QUEUE"):
        rt.preflight(env, rt.defaults())


def test_h07_schema_migration_must_precede_switch(store, monkeypatch):
    env, *_ = store
    monkeypatch.setattr(rt, "_pg", lambda _: 12)
    with pytest.raises(Problem, match="SWITCH_SCHEMA"):
        rt.preflight(env, rt.defaults())


def test_h07_free_space_interlock(store, monkeypatch):
    env, *_ = store
    real = shutil.disk_usage(env.root)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: real._replace(free=32 * 1024 * 1024 - 1))
    with pytest.raises(Problem, match="SWITCH_NO_SPACE"):
        rt.preflight(env, rt.defaults())


def test_h07_retired_key_verified_again_when_probing(store, monkeypatch):
    env, *_ = store
    raw, signed, objects, _ = env.timeproof.legacy
    monkeypatch.setattr(env.timeproof, "legacy", (raw, signed, objects, {}))
    with pytest.raises(Problem, match="SWITCH_PROBE"):
        rt.probe(env, rt.defaults())


@pytest.mark.parametrize("site", rt.STATIONS)
def test_h07_v2_detects_manifest_substitution_before_network(store, site):
    _, record, raw, checksum = store
    manifest = json.loads(raw)
    target = versions("v2", "v2", "v2")
    with pytest.raises(Problem, match="SWITCH_MANIFEST"):
        rt.check_transfer(
            target, site, manifest, raw=raw + b" ", checksum=checksum, evidence_id=record["id"]
        )
    with pytest.raises(Problem, match="SWITCH_MANIFEST"):
        rt.check_transfer(target, site, manifest, raw=raw, checksum="0" * 64, evidence_id=record["id"])
    with pytest.raises(Problem, match="SWITCH_MANIFEST"):
        rt.check_transfer(target, site, manifest, raw=raw, checksum=checksum, evidence_id="different-case")


def test_h07_release_catalog_uses_detached_signature_not_user_trust():
    entries = rt.catalog()
    assert len(entries) == 4 and len({i["sha256"] for i in entries}) == 4
    for item in entries:
        path = rt.ROOT / (item["component"] + "-" + item["version"] + ".json")
        assert item["ok"] and item["sha256"] == sha256(path.read_bytes()).hexdigest()
        assert item["signer"] == sha256(rt.PUBLIC).hexdigest()
        assert item["pg"] == [13] and item["queue"] == [12]


@pytest.mark.parametrize(
    "change",
    ["missing", "oversize", "digest", "untrusted", "wrong-version", "wrong-side", "duplicate", "bad-seal"],
)
def test_h07_damaged_candidate_does_not_disable_prior_version(tmp_path, change, monkeypatch):
    dest = tmp_path / "releases"
    shutil.copytree(rt.ROOT, dest)
    monkeypatch.setattr(rt, "ROOT", dest)
    path = dest / "service-v2.json"
    seal = path.with_suffix(".seal")
    if change == "missing":
        path.unlink()
    elif change == "oversize":
        path.write_bytes(b"x" * 8193)
    elif change == "digest":
        path.write_bytes(path.read_bytes() + b" ")
    elif change == "untrusted":
        p = json.loads(seal.read_bytes())
        p["signature"] = "00" * 64
        seal.write_text(json.dumps(p), "utf8")
    elif change == "duplicate":
        seal.write_bytes(b'{"signature":"00",' + seal.read_bytes()[1:])
    elif change == "bad-seal":
        seal.write_bytes(b"not-a-package")
    else:
        another = "service-v1" if change == "wrong-version" else "edge-v2"
        for item in (path, seal):
            item.write_bytes((dest / (another + item.suffix)).read_bytes())
    catalog = rt.catalog()
    failed = [r for r in catalog if not r["ok"]]
    assert len(failed) == 1 and failed[0]["error"] == "SWITCH_PACKAGE" and not failed[0]["sha256"]
    with pytest.raises(Problem, match="SWITCH_PACKAGE"):
        rt.archive(versions("v2", "v2", "v2"), "ST-03", {"rows": []})
    assert rt.archive(rt.defaults(), "ST-03", {"rows": []}) == {"rows": []}


def test_h07_unreachable_release_key_disables_both_components(monkeypatch):
    monkeypatch.setattr(rt, "PUBLIC", bytes(32))
    assert all(not i["ok"] for i in rt.catalog())


@pytest.mark.parametrize(
    "target",
    [
        {},
        None,
        {"service": "v1"},
        dict(rt.defaults(), foreign="v2"),
        dict(rt.defaults(), service=".."),
        dict(rt.defaults(), service=[]),
        dict(rt.defaults(), service=2),
    ],
)
def test_h07_untrusted_versions_rejected_before_io(target, monkeypatch):
    monkeypatch.setattr(rt, "_read", lambda _: pytest.fail("untrusted path reached the loader"))
    with pytest.raises(Problem, match="SWITCH_VERSION"):
        rt.preflight(SimpleNamespace(), target)


@pytest.mark.parametrize("site", ["", "all", "ST-04", 1, None])
def test_h07_scope_mismatch_does_not_enrich_unrelated_rows(site):
    rows = [row("other")]
    with pytest.raises(Problem, match="SWITCH_STATION"):
        rt.archive(versions("v2", "v2", "v2"), site, dict(rows=rows))


def test_h07_mixed_negotiation_and_projection_never_rewrite_original_material():
    rows = [
        row(),
        row(signed=False, frozen=True),
        row(state="QUARANTINED", signed=False),
        row(state="ABORTED", signed=False),
    ]
    payload = dict(rows=rows, recoveries=[], disk={"free": 5000})
    old = deepcopy(payload)
    target = versions("v2", "v2", "v1")
    result = rt.archive(target, "ST-03", payload)
    assert result["summary"] == dict(rows=4, verified=1, pending=1, frozen=1, bytes=184)
    assert [r["inspection"]["status"] for r in result["rows"]] == [
        "VERIFIED",
        "PENDING",
        "QUARANTINED",
        "ABORTED",
    ]
    assert rt.archive(target, None, payload) == old
    assert rt.archive(target, "RC-02", {"rows": []}) == {"rows": []}
    assert rt.archive(rt.defaults(), "ST-03", payload) == old
    assert payload == old


@pytest.mark.parametrize("kind", ["peers", "wire", "manifest"])
def test_h07_peer_capability_matrix_must_intersect(kind):
    service = rt._load("service", "v2")
    edge = rt._load("edge", "v1")
    with pytest.raises(Problem, match="SWITCH_MANIFEST" if kind == "manifest" else "SWITCH_INCOMPATIBLE"):
        if kind == "manifest":
            rt._ready({"service": dict(service, manifests=["1.1"])}, 13, 12, 64 * 1024 * 1024)
        else:
            rt._pair(service, dict(edge, **{kind: []}))


def test_h07_legacy_transfer_header_preserves_original_bytes_and_unknown_time():
    raw, packet, objects, ring = old_station()
    header = json.loads(raw)
    for triple in PAIRS:
        rt.check_transfer(versions(*triple), "ST-03", header, raw=raw, checksum=sha256(raw).hexdigest())
    restored = rt.project(raw, packet, objects, ring)
    assert (
        restored["receipt_verified"] and restored["monotonic_known"] is None and json.loads(raw) == header
    )
    with pytest.raises(Problem, match="SWITCH_MANIFEST"):
        rt.check_transfer(rt.defaults(), "ST-03", dict(header, schema_version="9.9"))

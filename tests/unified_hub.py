"""WH1 acceptance with signed simulator recordings, real TLS, interrupted transfers and disaster recovery."""

import shutil
from base64 import b64encode
from hashlib import sha256

import pytest

from core.common import Problem, decode
from pilot import dr_archive as dr
from pilot import dr_archive_db as checks
from pilot import intake_process
from pilot import net_hub as hub
from pilot import net_wire as wire
from pilot import unified_hub as originals
from pilot.live_service import Service, next_parcel
from pilot.persist_archive import encode
from pilot.rc_service import ReturnService
from tests.dr_archive import activate, compare
from tests.hub_process import local, process


def _prepare(tmp_path_factory, controller):
    root = tmp_path_factory.mktemp("origin")
    source = root / "station"
    with controller(source) as service:
        row = next_parcel(service)
        assert row["state"] == "VERIFIED"
    folder = source / "attempts" / row["attempt"]
    packet = decode((folder / "attempt.json").read_bytes())
    report = packet["report"]
    proof = report["lane"]["evidence"]
    prepared = root / "prepared" / report["attempt"]
    shutil.copytree(folder, prepared)
    condition = note = ""
    net = proof["net_g"]
    if controller is ReturnService:
        result = intake_process.run(
            folder,
            report,
            out=prepared / "intake",
            condition="DAMAGED",
            note="箱角破损",
            ice_present=False,
            other_present=True,
        )
        net = result["net_g"]
        condition, note = result["condition"], result["note"]
    meta = dict(
        station=report["station"],
        parcel="SIM-PAR-0112",
        attempt=report["attempt"],
        receipt=proof["receipt_id"],
        net_g=net,
    )
    chain = dict(
        **meta, actor="operator", approved_by="manager", condition=condition, note=note, mode="SIMULATED"
    )
    (prepared / "chain.json").write_bytes(encode(chain))
    return prepared, meta


@pytest.fixture(scope="module")
def shipment(tmp_path_factory):
    return _prepare(tmp_path_factory, Service)


@pytest.fixture(scope="module")
def returned(tmp_path_factory):
    return _prepare(tmp_path_factory, ReturnService)


@pytest.fixture
def center(tmp_path):
    home = tmp_path / "wh1"
    local(home)
    return home


def _begin(home, bundle):
    folder, meta = bundle
    files = originals._folder(folder, meta)
    with hub.transaction(home) as c:
        return originals.remote(c, meta["station"], "LOCAL", dict(op="begin", meta=meta, files=files))


def _part(home, bundle, ack, name, pos=0, raw=None):
    folder, meta = bundle
    if raw is None:
        with (folder / name).open("rb") as src:
            src.seek(pos)
            raw = src.read(originals.BLOCK)
    with hub.transaction(home) as c:
        return originals.remote(
            c,
            meta["station"],
            "LOCAL",
            dict(
                op="part",
                attempt=meta["attempt"],
                digest=ack["digest"],
                name=name,
                pos=pos,
                raw=b64encode(raw).decode(),
            ),
        )


def test_empty_extension_is_read_only(center):
    assert originals.list_records(center) == []
    with hub.transaction(center) as c:
        assert not originals._exists(c)
        assert checks.inspect(c)["receipts"] == 0


def test_signed_origins_search_round_trip(center, shipment, returned, tmp_path):
    first = originals.ingest(center, *shipment)
    second = originals.ingest(center, *returned)
    assert first["weights"] == {} and second["weights"]["other_g"] > 0
    assert second["weights"]["ice_g"] == 0
    assert second["chain"]["condition"] == "DAMAGED" and second["chain"]["note"] == "箱角破损"
    assert originals.list_records(center, limit=1) == [second]
    assert originals.list_records(center, parcel="SIM-PAR-0112") == [second, first]
    assert not originals.list_records(center, parcel="SIM-PAR-011")
    for bundle, record in ((shipment, first), (returned, second)):
        attempt = record["attempt"]
        assert originals.ingest(center, *bundle) == record
        assert originals.list_records(center, station=record["station"]) == [record]
        assert originals.list_records(center, attempt=attempt) == [record]
        assert originals.verify(center, attempt) == record
        out = tmp_path / attempt
        assert originals.export(center, attempt, out) == record
        for f in record["files"]:
            path = f["name"]
            raw = originals.read(center, attempt, path)
            assert raw == (bundle[0] / path).read_bytes() == (out / path).read_bytes()
            assert len(raw) == f["bytes"] and sha256(raw).hexdigest() == f["sha256"]
        with pytest.raises(Problem, match="ORIGINAL_DIRECTORY"):
            originals.export(center, attempt, out)
    with hub.transaction(center) as c:
        assert c.execute("select count(*) from hub_log where operation='original'").fetchone()[0] == 2
        assert checks.inspect(c)["receipts"] == 2


@pytest.mark.parametrize(
    "name",
    [
        "../access.json",
        "clips/../chain.json",
        "/chain.json",
        "clips\\top.ts",
        "clips/hidden.ts",
        "chain.json:secret",
    ],
)
def test_read_only_exact_manifest_member(center, name, shipment):
    ack = originals.ingest(center, *shipment)
    with pytest.raises(Problem, match="ORIGINAL_FILE"):
        originals.read(center, ack["attempt"], name)


@pytest.mark.parametrize(
    "name",
    [
        "attempt.json",
        "scan.json",
        "chain.json",
        "clips/top.ts",
        "evidence/receipt.json",
        "evidence/trace.json",
        "evidence/lock.png",
        "evidence/receipt-key.json",
        "evidence/trial.json",
    ],
)
def test_preflight_rejects_even_if_manifest_rebuilt(tmp_path, center, shipment, name):
    copy = tmp_path / "copy"
    shutil.copytree(shipment[0], copy)
    path = copy / name
    if name == "chain.json":
        path.write_bytes(encode(dict(decode(path.read_bytes()), mode="HARDWARE")))
    elif name == "attempt.json":
        path.write_bytes(encode(dict(decode(path.read_bytes()), signature="0" * 128)))
    else:
        path.write_bytes(path.read_bytes() + b"#")
    with pytest.raises(Problem, match="ORIGINAL_PROOF"):
        originals.ingest(center, copy, shipment[1])
    assert not originals.list_records(center)


@pytest.mark.parametrize(
    "fault", ["missing", "image", "weight", "judgement", "timeline", "stream", "extra"]
)
def test_intake_requires_complete_matching_evidence(tmp_path, center, returned, fault):
    copy = tmp_path / "copy"
    shutil.copytree(returned[0], copy)
    path = copy / "intake" / "result.json"
    result = decode(path.read_bytes())
    if fault == "missing":
        (copy / "intake" / "opened.png").unlink()
    elif fault == "image":
        (copy / "intake" / "inspection.png").write_bytes(b"wrong")
    elif fault == "weight":
        result["measurements"][0]["g"] += 10
    elif fault == "judgement":
        result["condition"] = "UNKNOWN"
    elif fault == "timeline":
        result["events"]["opened"] = 0
    elif fault == "stream":
        result["streams"][0]["bytes"] += 1
    else:
        (copy / "intake" / "unknown.json").write_bytes(b"{}")
    path.write_bytes(encode(result))
    with pytest.raises(Problem):
        originals.ingest(center, copy, returned[1])
    assert not originals.list_records(center)


def test_partial_copy_resumed_after_crash_and_tampered_prefix_rewound(center, shipment):
    folder, meta = shipment
    ack = _begin(center, shipment)
    name = "clips/top.ts"
    first = _part(center, shipment, ack, name)
    assert _part(center, shipment, ack, name) == first
    assert _begin(center, shipment)["offsets"][name][0] == first["pos"]
    assert originals.list_records(center) == []
    with pytest.raises(Problem, match="ORIGINAL_MISSING"):
        originals.verify(center, meta["attempt"])
    with hub.transaction(center) as c:
        assert checks.inspect(c)["pending"] == 1
        c.execute("update unified_piece set raw=zeroblob(length(raw)) where name=?", (name,))
    committed = originals.ingest(center, *shipment)
    assert originals.read(center, committed["attempt"], name) == (folder / name).read_bytes()
    with pytest.raises(Problem, match="ORIGINAL_CONFLICT"):
        _part(center, shipment, ack, name)


@pytest.mark.parametrize("station", ["ST-03", "RC-02"])
def test_paired_tls_resumes_before_and_after_commit(
    center, tmp_path, shipment, returned, station, monkeypatch
):
    bundle = shipment if station == "ST-03" else returned
    other = returned if station == "ST-03" else shipment
    node = tmp_path / "node"
    invite = tmp_path / "pair.json"
    hub.issue(center, station, invite)
    original = wire._call
    drop = ["part", "finish"]
    sent = []

    def unreliable(*args):
        result = original(*args)
        operation = args[3]["data"]
        if operation["op"] == "part":
            sent.append((operation["name"], operation["pos"]))
        if drop and operation["op"] == drop[0]:
            drop.pop(0)
            raise Problem(503, "NET_OFFLINE")
        return result

    with process("server", center):
        identity = wire.enroll(node, invite)
        with pytest.raises(Problem, match="NET_AUTH"):
            originals.upload(node, *other)
        monkeypatch.setattr(wire, "_call", unreliable)
        with pytest.raises(Problem, match="NET_OFFLINE"):
            originals.upload(node, *bundle)
        assert not originals.list_records(center)
        with pytest.raises(Problem, match="NET_OFFLINE"):
            originals.upload(node, *bundle)
        assert len(sent) == len(set(sent)) and not drop
        (expected,) = originals.list_records(center)
        assert originals.upload(node, *bundle) == expected
        assert expected == originals.verify(center, expected["attempt"])
        hub.revoke(center, station, identity["device"])
        with pytest.raises(Problem, match="NET_AUTH"):
            originals.upload(node, *bundle)
    assert len(originals.list_records(center)) == 1


def test_central_archive_restore_verified_and_pending_originals(center, tmp_path, shipment, returned):
    vault, key = tmp_path / "vault", tmp_path / "outside.key"
    dr.configure(center, vault, key, interval=60, keep=3)
    first = originals.ingest(center, *shipment)
    ack = _begin(center, returned)
    _part(center, returned, ack, "clips/top.ts")
    archived = dr.backup(center)["archive"]
    restored = tmp_path / "staged"
    marker = dr.restore(vault / archived, key, restored)
    compare(restored, vault, archived)
    activate(restored, marker["archive_id"])
    assert originals.list_records(restored) == [first]
    assert originals.verify(restored, first["attempt"]) == first
    assert "clips/top.ts" in _begin(restored, returned)["offsets"]
    second = originals.ingest(restored, *returned)
    assert len(originals.list_records(restored)) == 2
    assert originals.verify(restored, second["attempt"]) == second
    assert originals.list_records(center) == [first]


def test_modified_received_original_not_exportable(center, shipment, tmp_path):
    row = originals.ingest(center, *shipment)
    attempt = row["attempt"]
    with hub.transaction(center) as c:
        c.execute("update unified_piece set raw=zeroblob(length(raw)) where name='clips/side.ts'")
    for fn in [
        lambda: originals.read(center, attempt, "clips/side.ts"),
        lambda: originals.verify(center, attempt),
        lambda: originals.export(center, attempt, tmp_path / "out"),
    ]:
        with pytest.raises(Problem):
            fn()
    assert not (tmp_path / "out").exists()

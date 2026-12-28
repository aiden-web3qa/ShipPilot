"""WH1 offline key renewal, signed transitions, interrupted cutover and queue replay."""

import json
import secrets
import sqlite3
import sys
from datetime import datetime, timedelta
from uuid import uuid4

import pytest

from core.common import Problem, decode
from pilot import dr_cert as cert
from pilot import net_hub as hub
from pilot import net_node as node
from pilot import net_wire as wire
from pilot.net_server import check
from pilot.persist_archive import encode
from pilot.persist_service import locked
from tests.hub_process import local, process


@pytest.fixture
def center(tmp_path):
    home = tmp_path / "central hub"
    local(home)
    return home


def station(path, profile):
    path.mkdir()
    row = dict(profile, station="ST-03", device=uuid4().hex, token=secrets.token_hex(32))
    (path / "access.json").write_bytes(encode(row))
    return row


@pytest.fixture(scope="module")
def transitions(tmp_path_factory):
    root = tmp_path_factory.mktemp("public_chain")
    home = root / "hub"
    original = local(home)
    first = cert.rotate(home, original["fingerprint"])
    first_public = root / "first"
    cert.export(home, first_public)
    second = cert.rotate(home, first["fingerprint"])
    second_public = root / "second"
    cert.export(home, second_public)
    return original, first_public, first, second_public, second


def test_cert_rotation_keeps_queued_video_identity_and_receipts(center, tmp_path):
    device = tmp_path / "station"
    invite = tmp_path / "invitation"
    retired = hub.profile(center)
    with process("server", center):
        hub.issue(center, "ST-03", invite)
        pair = wire.enroll(device, invite)
        with node.station(device) as unit:
            unit.sync()
            hub.board(
                center,
                "lead",
                dict(
                    id=uuid4().hex,
                    action="assign",
                    station="ST-03",
                    revision=hub.board(center)["revision"],
                    parcel="ROTATE-001",
                ),
            )
            assert unit.sync()["job"]["stage"] == "LEASED"
            assert unit.act("start")["pending"] == 1
            assert unit.act("finish")["pending"] == 2
            with pytest.raises(RuntimeError):
                cert.rotate(center, retired["fingerprint"])
    pending = tmp_path / "unused"
    hub.issue(center, "ST-04", pending)
    old = wire.load(device / "access.json")
    changed = cert.rotate(center, retired["fingerprint"])
    assert changed["generation"] == 1 and changed["fingerprint"] != retired["fingerprint"]
    assert changed["result"] == "committed"
    assert check(center)["fingerprint"] == changed["fingerprint"]
    with hub.transaction(center) as c:
        rows = c.execute("select station,ticket,secret from hub_bind").fetchall()
        assert list(map(tuple, rows)) == [("ST-03", None, hub.fingerprint(old["token"]))]
    for invitation, code in ((invite, "ST-03"), (pending, "ST-04")):
        with pytest.raises(Problem, match="NET_AUTH"):
            hub.remote(
                center,
                "/v1/enroll",
                wire.load(invitation)["ticket"],
                dict(pair, station=code, token=old["token"]),
            )
    with process("server", center):
        bundle = tmp_path / "updates"
        cert.export(center, bundle)
        raw = bundle.read_bytes()
        assert b"PRIVATE KEY" not in raw and b"secret" not in raw
        for secret in (old["token"], pair["device"], wire.load(invite)["ticket"]):
            assert secret.encode() not in raw
        with node.station(device) as unit:
            with pytest.raises(Problem, match="NET_TLS"):
                unit.sync()
            assert unit.status()["pending"] == 2
            with pytest.raises(RuntimeError):
                cert.update(device, bundle, changed["fingerprint"])
        result = cert.update(device, bundle, changed["fingerprint"])
        assert result["device"] == pair["device"]
        assert wire.load(device / "access.json")["token"] == old["token"]
        with node.station(device) as unit:
            synced = unit.sync()
            assert not synced["blocked"] and synced["pending"] == 0
            receipt = synced["last_receipt"]
            assert unit.sync()["last_receipt"] == receipt
    cert.rotate(center, changed["fingerprint"])
    with hub.transaction(center) as c:
        assert hub.verify(c, receipt)["parcel"] == "ROTATE-001"
        assert c.execute("select count(*) from net_upload where op='finish'").fetchone()[0] == 1


@pytest.mark.parametrize("position", ["offline", "enrolled_later", "sequential"])
def test_cert_catches_up_without_accepting_rollback(tmp_path, transitions, position):
    original, first_file, first, second_file, second = transitions
    device = tmp_path / "node"
    middle = decode(first_file.read_bytes())["steps"][0]["target"]
    prior = station(device, middle if position == "enrolled_later" else original)
    if position == "sequential":
        assert cert.update(device, first_file, first["fingerprint"])["generation"] == 1
    result = cert.update(device, second_file, second["fingerprint"])
    assert result["generation"] == 2
    active = wire.load(device / "access.json")
    assert active["fingerprint"] == second["fingerprint"]
    assert active["device"] == prior["device"] and active["token"] == prior["token"]
    for bundle, info in ((first_file, first), (second_file, second)):
        with pytest.raises(Problem, match="DR_CERT_STALE"):
            cert.update(device, bundle, info["fingerprint"])
    assert wire.load(device / "access.json") == active


@pytest.mark.parametrize(
    "fault",
    [
        "wrong-hub",
        "bad-origin",
        "same-key",
        "wrong-port",
        "bad-host",
        "bad-leaf",
        "no-target",
        "extra-field",
        "bad-version",
        "wrong-signature",
        "reordered",
        "gap",
        "wrong-pin",
        "old-generation",
        "other-root",
        "malformed",
        "wrong-shape",
        "duplicate",
        "oversize",
    ],
)
def test_cert_damaged_or_misrouted_update_never_changes_node(tmp_path, transitions, fault):
    original, _, first, second_file, second = transitions
    device = tmp_path / "node"
    other = (
        hub.initialize(tmp_path / "other", original["host"], original["port"])
        if fault == "wrong-hub"
        else original
    )
    row = station(device, other)
    path = tmp_path / "input"
    document = decode(second_file.read_bytes())
    steps = document["steps"]
    expected = second["fingerprint"]
    match fault:
        case "bad-origin":
            document["initial"]["fingerprint"] = "a" * 64
        case "same-key":
            steps[0]["target"] = original
        case "wrong-port":
            steps[1]["target"]["port"] = 1024 if original["port"] != 1024 else 1025
        case "bad-host":
            steps[1]["target"]["host"] = "10.90.0.1"
        case "bad-leaf":
            steps[-1]["target"]["certificate"] += "EXTRA"
        case "no-target":
            del steps[1]["target"]
        case "extra-field":
            steps[0]["token"] = "not allowed"
        case "bad-version":
            document["format"] = "other"
        case "wrong-signature":
            steps[0]["signature"] = "0" * 512
        case "reordered":
            steps.reverse()
        case "gap":
            steps.pop(0)
        case "wrong-pin":
            expected = first["fingerprint"]
        case "old-generation" | "other-root":
            row["tls_generation" if fault == "old-generation" else "tls_root"] = 3
            (device / "access.json").write_bytes(encode(row))
        case "wrong-shape":
            steps[0] = []
    raw = {
        "malformed": b"[]",
        "duplicate": b'{"steps":[],"steps":[]}',
        "oversize": b"." * (cert.LIMIT + 1),
    }.get(fault, encode(document))
    path.write_bytes(raw)
    with pytest.raises(Problem):
        cert.update(device, path, expected)
    assert wire.load(device / "access.json") == row


@pytest.mark.parametrize(
    "target", [cert.PENDING, "server.key", "server.pem", cert.HISTORY, "endpoint.json"]
)
def test_cert_recovery_respects_database_commit_point(center, tmp_path, monkeypatch, target):
    original = hub.profile(center)
    invite = tmp_path / "ticket"
    hub.issue(center, "ST-04", invite)
    write = cert.atomic

    def interrupt(path, data):
        write(path, data)
        if path.name == target:
            raise OSError("Simulated power loss")

    with monkeypatch.context() as patch:
        patch.setattr(cert, "atomic", interrupt)
        with pytest.raises(OSError, match="power loss"):
            cert.rotate(center, original["fingerprint"])
    assert (center / cert.PENDING).exists()
    with pytest.raises(Problem, match="NET_ROTATING"):
        hub.board(center)
    with pytest.raises(Problem, match="NET_ROTATING"):
        cert.rotate(center, original["fingerprint"])
    info = cert.recover(center)
    committed = target != cert.PENDING
    assert info["result"] == ("committed" if committed else "rolled_back")
    assert (info["fingerprint"] == original["fingerprint"]) != committed
    assert check(center)["fingerprint"] == info["fingerprint"]
    assert not (center / cert.PENDING).exists()
    with hub.transaction(center) as c:
        assert c.execute("select count(*) from hub_bind").fetchone()[0] == int(not committed)
    with pytest.raises(Problem, match="DR_NO_ROTATION"):
        cert.recover(center)


@pytest.mark.parametrize("fault", ["broken", "foreign", "key", "isolated", "removed_marker"])
def test_cert_malformed_pending_fails_closed(center, tmp_path, monkeypatch, fault):
    original = hub.profile(center)
    other = tmp_path / "other"
    local(other)
    with monkeypatch.context() as patch:

        def interrupt(_):
            raise OSError("Simulated restart")

        patch.setattr(cert, "_finish", interrupt)
        with pytest.raises(OSError):
            cert.rotate(center, original["fingerprint"])
    pending = center / cert.PENDING
    home = center
    if fault == "broken":
        pending.write_bytes(b"{}")
    if fault == "foreign":
        (other / cert.PENDING).write_bytes(pending.read_bytes())
        home = other
    if fault == "key":
        state = decode(pending.read_bytes())
        state["key"] = (other / "server.key").read_text("ascii")
        pending.write_bytes(encode(state))
    if fault == "isolated":
        (center / "recovery.pending").write_bytes(b"hold")
    if fault == "removed_marker":
        with sqlite3.connect(center / hub.DB) as c:
            c.execute("create table dr_recovery(activated int)")
            c.execute("insert into dr_recovery values(0)")
        c.close()
    before = (home / "server.key").read_bytes()
    with pytest.raises(Problem):
        cert.recover(home)
    assert (home / "server.key").read_bytes() == before
    assert (home / cert.PENDING).is_file()


@pytest.mark.parametrize(
    "failure", ["old-pin", "occupied", "inside", "relative", "generation-zero", "locked"]
)
def test_cert_operator_errors_do_not_commit(center, tmp_path, failure):
    old = hub.profile(center)
    target = tmp_path / "result"
    if failure == "locked":
        with locked(center), pytest.raises(RuntimeError):
            cert.rotate(center, old["fingerprint"])
    else:
        if failure == "occupied":
            target.write_bytes(b"previous")
        if failure == "inside":
            target = center / "public"
        if failure == "relative":
            target = target.relative_to(tmp_path)
        with pytest.raises(Problem):
            if failure == "old-pin":
                cert.rotate(center, "a" * 64)
            else:
                cert.export(center, target)
    assert hub.profile(center) == old and cert.status(center)["generation"] == 0
    if failure == "occupied":
        assert target.read_bytes() == b"previous"
    else:
        assert not target.exists()


@pytest.mark.parametrize("damage", ["key", "certificate", "history", "extra", "journal"])
def test_cert_inconsistent_hub_prevents_further_rotation(center, tmp_path, damage):
    info = cert.rotate(center, hub.profile(center)["fingerprint"])
    history = center / cert.HISTORY
    if damage == "key":
        (center / "server.key").write_bytes(b"invalid")
    if damage == "certificate":
        (center / "server.pem").write_bytes(b"invalid")
    if damage == "history":
        history.unlink()
    if damage == "extra":
        history.write_bytes(encode(decode(history.read_bytes()) | {"secret": "blocked"}))
    if damage == "journal":
        with hub.transaction(center) as c:
            c.execute("delete from hub_log where operation='rotate'")
    path = tmp_path / "export"
    with pytest.raises(Problem):
        cert.export(center, path)
    with pytest.raises(Problem):
        cert.rotate(center, info["fingerprint"])
    assert not path.exists() and not (center / cert.PENDING).exists()


@pytest.mark.parametrize("days", [-1, 366, 1.25, True, "30"])
def test_cert_warning_must_have_bounded_days(center, days):
    with pytest.raises(Problem, match="DR_CERT_DAYS"):
        cert.status(center, days)


def test_cert_warning_exact_threshold_and_expired_renewal(center, tmp_path, monkeypatch):
    info = cert.status(center)
    end = datetime.fromisoformat(info["expires"])
    for interval, valid, warning in (
        (timedelta(days=30, seconds=1), True, False),
        (timedelta(days=30), True, True),
        (timedelta(seconds=1), True, True),
        (timedelta(0), False, True),
        (timedelta(days=-1), False, True),
        (timedelta(days=366), False, True),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(cert, "now", lambda delta=interval: end - delta)
            status = cert.status(center)
            assert (status["valid"], status["warning"]) == (valid, warning)
    with monkeypatch.context() as patch:
        patch.setattr(cert, "now", lambda: end + timedelta(days=1))
        patch.setattr(hub, "now", cert.now)
        new = cert.rotate(center, info["fingerprint"])
        assert new["valid"] and new["days"] == 365
        exported = tmp_path / "public"
        cert.export(center, exported)
        station(tmp_path / "node", decode(exported.read_bytes())["initial"])
        patch.setattr(cert, "now", lambda: end + timedelta(days=367))
        with pytest.raises(Problem, match="DR_CERT_TIME"):
            cert.update(tmp_path / "node", exported, new["fingerprint"])


def test_cert_cli_explicit_confirmation_and_safe_errors(center, tmp_path, monkeypatch, capsys):
    def invoke(home, action, *flags, success=True):
        monkeypatch.setattr(sys, "argv", ["dr_cert", action, "--home", str(home), *map(str, flags)])
        assert cert.main() == (0 if success else 2)
        output = capsys.readouterr()
        assert "PRIVATE KEY" not in output.out and "token" not in output.out
        if success:
            assert not output.err
            return json.loads(output.out)
        assert not output.out
        return output.err.strip()

    original = hub.profile(center)
    device = tmp_path / "node"
    station(device, original)
    bundle = tmp_path / "bundle.json"
    pin = invoke(center, "status", "--warn-days", 30)["fingerprint"]
    assert invoke(center, "rotate", "--expect", "incorrect", success=False) == "DR_CERT_CHANGED"
    new = invoke(center, "rotate", "--expect", pin)["fingerprint"]
    assert invoke(center, "export", "--out", bundle)["fingerprint"] == new
    assert invoke(device, "update", "--bundle", bundle, "--expect", new)["generation"] == 1
    assert invoke(center, "recover", success=False) == "DR_NO_ROTATION"

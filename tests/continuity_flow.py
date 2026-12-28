"""Live cookie gateway -> isolated rebuild -> signed review. Uses dedicated temporary profiles."""

import json
import os
import time
from contextlib import closing
from copy import deepcopy
from pathlib import Path

import pytest

from core.common import Problem
from pilot import continuity as h6
from pilot.persist_check import crosscheck
from pilot.persist_service import Repository, locked
from pilot.verify_report import verify
from tests.identity_floor import INITIAL, NEW, RC, command, get, issue, post, recording
from tests.identity_gateway import identify, login, new_client
from tests.storage_service import REASON, action, capture, order, users
from tests.test_service import key

STATE = "/continuity/state"
OP = "/continuity/actions"


def request(client, op, ident, status=200, **body):
    return post(client, OP, dict(action=op, id=ident, **body), status)


def find(state, ident):
    return next(i["result"] for i in state["points"] if i["id"] == ident)


def create(admin, name, role):
    identify(
        admin,
        "create",
        dict(username=name, display=name, roles=[role], password=INITIAL, reason=REASON, expires_at=None),
    )
    client = new_client(str(admin.base_url).rstrip("/"))
    login(client, name, INITIAL)
    identify(client, "password", dict(current=INITIAL, password=NEW))
    return closing(client)


def receiving(h):
    h.headers["X-Station"] = RC
    tid = issue(h)["shift_ticket_id"]
    sid = recording(h, tid, "CA-" + RC)

    def physical(step, **data):
        post(h, f"/lab/device?station={RC}&sid={sid}&action=" + step, data)

    physical("outside", slot="R-29", hand_off_id="H-29")
    tare = dict(packaging_g=180, ice_g=0, other_tare_g=0)
    physical("standard", **tare)
    physical("unpack")
    command(h, sid, tid, "SET_TARE", **tare, tare_record_id=key())
    physical("components", goods_g=2100)
    time.sleep(0.25)
    command(h, sid, tid, "SEAL", weight_version=2, seal_ref="SEAL-H06")
    path = "/lab/archive?station=" + RC
    eid = get(h, path)["rows"][0]["id"]
    post(h, "/lab/archive/" + eid + "?station=" + RC, {})
    assert get(h, path)["rows"][0]["verified"]
    return eid


def save(name, data):
    if target := os.getenv("CONTINUITY_REPORT"):
        folder = Path(target) / "flow"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(json.dumps(data, indent=2, ensure_ascii=False), "utf8")


def test_h06_dual_station_rebuild_and_restrict_then_review(tmp_path):
    home = tmp_path / "仓库"
    dest = tmp_path / "外置备份"
    witness = tmp_path / "审计独立核查"
    with locked(home):
        repo = Repository(home, dest, witness_root=witness)
        with repo.live() as env, users(env) as (a, b, h, sender):
            state = get(a, STATE)
            assert state["external"] and state["external_witness"]
            assert state["points"][0]["available"]
            initial = state["points"][0]["id"]
            order(h)
            shipped = capture(sender, a)
            with (
                create(a, "h6lead", "SUPERVISOR") as lead,
                create(a, "h6receiving", "RECEIVER") as receiver,
            ):
                returned = receiving(receiver)
                point = action(a, "backup")["backups"][0]["id"]
                check = find(request(a, "inspect", point), point)
                assert check["current"] and check["consistent"] and check["anchored"]
                assert all(x["total"] == x["checked"] == 1 for x in check["samples"])
                assert not check["differences"] and not check["lost_receipts"]
                assert check["counts"]["receipts"] == 2
                assert returned in h6.load(repo, repo.get(point))["evidence"]
                args = dict(run_id=check["run_id"], reason=REASON)
                assert request(a, "review", point, 403, **args)["code"] == "SAME_OPERATOR"
                assert request(a, "report", point, 409, run_id=check["run_id"])["code"] == "REVIEW_REQUIRED"
                assert (
                    request(b, "review", point, 409, run_id="old", reason=REASON)["code"] == "NEWER_STATE"
                )
                reviewed = find(request(b, "review", point, **args), point)
                assert reviewed["review"]["actor"] == "secondadmin"
                assert request(b, "review", point, 409, **args)["code"] == "REVIEWED"
                packet = request(a, "report", point, run_id=check["run_id"])
                assert verify(packet, state["fingerprint"]) == packet["sha256"]
                assert not packet["report"]["production_open"]
                assert all(v not in str(packet) for v in (INITIAL, NEW, "OUT-0081", "IN-9016", env.session))
                save("matched.json", packet)
                save("pin.json", dict(fingerprint=state["fingerprint"]))
                first = find(request(a, "inspect", initial), initial)
                assert len(first["lost_receipts"]) == 2 and set(first["blocked_stations"]) == {
                    "ST-03",
                    "RC-02",
                }
                assert first["consistent"] and not first["current"]
                request(b, "review", initial, run_id=first["run_id"], reason=REASON)
                save("missing.json", request(b, "report", initial, run_id=first["run_id"]))
                url = "/v1/evidence/" + shipped["id"]
                result = post(
                    lead,
                    url + "/holds",
                    dict(
                        expected_version=get(lead, url)["version"],
                        action="HOLD",
                        hold_id=None,
                        reason=REASON,
                        review_at="2099-01-01T00:00:00.000Z",
                    ),
                )
                assert result["frozen"]
                assert find(get(b, STATE), point)["stale"]
                before = crosscheck(env)
                check = find(request(a, "inspect", point), point)
                assert check["consistent"] and check["replay"]["holds"] == 1 and not check["current"]
                assert not check["lost_receipts"]
                assert crosscheck(env) == before and before["holds"] == 1
                assert request(b, "review", point, 409, **args)["code"] == "NEWER_STATE"
                request(b, "review", point, run_id=check["run_id"], reason=REASON)
                save("restricted.json", request(b, "report", point, run_id=check["run_id"]))
                assert action(a, "request", point, 409)["code"] == "NEWER_STATE"
                assert not repo.pending()
            assert not list(home.glob("scratch-*"))
        repo = Repository(home)
        assert repo.witness.parent == witness
        with repo.live() as env, users(env) as (a, b, h, sender):
            state = get(b, STATE)
            assert find(state, point)["review"]["actor"] == "secondadmin"
            assert verify(request(b, "report", point, run_id=check["run_id"]), state["fingerprint"])
            assert crosscheck(env)["holds"] == 1


@pytest.fixture(scope="module")
def instance(tmp_path_factory):
    home = tmp_path_factory.mktemp("h06-access")
    with locked(home):
        repo = Repository(home)
        with repo.live() as env, users(env) as (a, b, h, sender):
            yield repo, a, b, h, repo.data["backups"][0]


@pytest.mark.parametrize(
    "field",
    [
        "id",
        "install",
        "at",
        "epoch",
        "generation",
        "checks",
        "fingerprint",
        "public_key",
        "signature",
        "inventory",
    ],
)
def test_h06_signed_witness_substitution_detection(instance, field):
    from pilot import persist_archive as ar

    repo, a, b, h, r = instance
    path = h6.location(repo, r)
    data = path.read_bytes()
    tag = "witness/" + r["id"]
    packet = ar.read(path, repo.key, tag)
    copy = deepcopy(r)
    if field in packet:
        packet[field] = "00" * 32
    else:
        packet["report"][field] = {} if field in ("inventory", "checks") else "altered"
        # Even changing the local copy of the digest cannot forge the signature.
        from core.common import digest

        copy["witness"] = packet["sha256"] = digest(packet["report"])
    try:
        ar.store(path, repo.key, tag, packet)
        with pytest.raises(Problem, match="BASELINE_INVALID"):
            h6.load(repo, copy)
    finally:
        ar.atomic(path, data)
    assert h6.load(repo, r)


@pytest.mark.parametrize("op", ["inspect", "review", "report"])
def test_h06_admin_boundary(instance, op):
    repo, a, b, h, r = instance
    assert h.get(STATE).status_code == 403
    assert request(h, op, r["id"], 403)["code"] == "ACCOUNT_DENIED"
    with new_client(str(a.base_url).rstrip("/")) as anon:
        assert anon.get(STATE).status_code == 401
        assert request(anon, op, r["id"], 401)["code"] == "LOGIN_REQUIRED"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"action": "drop"},
        {"action": "inspect"},
        {"action": "inspect", "id": "../private"},
        {"action": "review", "id": "123", "reason": "short"},
        {"action": "report", "id": "0" * 32, "unsafe": True},
        {"action": "inspect", "id": "0" * 32, "actor": "someone"},
    ],
)
def test_h06_reject_extra_or_missing_fields(instance, body):
    repo, a, b, h, r = instance
    assert post(a, OP, body, 422)["code"] in ("FIELDS", "BACKUP_MISSING")


def test_h06_integrity_blocker_never_activates(instance):
    from pilot.persist_archive import atomic

    repo, a, b, h, r = instance
    path = h6.location(repo, r)
    orig = path.read_bytes()
    active = repo.data["active"]
    try:
        path.unlink()
        assert request(a, "inspect", r["id"], 409)["code"] == "BASELINE_MISSING"
        assert action(a, "drill", r["id"], 409)["code"] == "BASELINE_MISSING"
        atomic(path, orig[:-3])
        assert request(a, "inspect", r["id"], 409)["code"] == "BASELINE_INVALID"
        assert not repo.pending() and repo.data["active"] == active
    finally:
        atomic(path, orig)


def test_h06_password_change_prevents_review_of_another_session(instance):
    repo, a, b, h, r = instance
    doc = find(request(a, "inspect", r["id"]), r["id"])
    identify(a, "password", dict(current=INITIAL, password=NEW))
    assert request(b, "review", r["id"], 409, run_id=doc["run_id"], reason=REASON)["code"] == "NEWER_STATE"


def test_h06_online_damage_stops_only_affected_intake_until_reviewed_repair(tmp_path):
    from pilot.continuity_inventory import inventory

    with locked(tmp_path):
        repo = Repository(tmp_path)
        with repo.live() as env, users(env) as (a, b, h, sender):
            order(h)
            capture(sender, a)
            point = action(a, "backup")["backups"][0]["id"]
            row = next(iter(inventory(env)["assets"].values()))
            path = env.storage.path(row["object_ref"], row["version_id"])
            original = path.read_bytes()
            try:
                path.write_bytes(original[:-1])
                data = request(a, "inspect", point)
                hazard = data["protection"]
                report = find(data, point)
                assert hazard["stations"] == report["blocked_stations"] == ["ST-03"]
                assert report["consistent"] and report["differences"]
                assert Repository(tmp_path).data["protection"]["id"] == hazard["id"]
                assert (
                    post(sender, "/v1/shifts", env.shift_body("ST-03"), 409)["code"]
                    == "RECONCILIATION_HOLD"
                )
                assert post(sender, "/edge/v1/scans", {}, 409)["code"] == "RECONCILIATION_HOLD"
                with create(a, "unaffected", "RECEIVER") as rc:
                    rc.headers["X-Station"] = RC
                    assert issue(rc)["actor_id"] == "unaffected"
                with create(a, "checker06", "SUPERVISOR") as lead:
                    assert (
                        post(lead, "/v1/exports", dict(purpose="INTERNAL"), 409)["code"]
                        == "RECONCILIATION_HOLD"
                    )
            finally:
                path.write_bytes(original)
            assert get(b, STATE)["protection"]
            new = action(a, "backup")["backups"][0]["id"]
            checked = find(request(a, "inspect", new), new)
            assert not checked["differences"] and checked["incident_id"] == hazard["id"]
            args = dict(run_id=checked["run_id"], reason=REASON)
            reject = dict(args, incident_id=hazard["id"])
            assert request(b, "resolve", new, 403, **reject)["code"] == "REVIEW_REQUIRED"
            request(b, "review", new, **args)
            assert request(a, "resolve", new, 403, **reject)["code"] == "REVIEW_REQUIRED"
            assert request(b, "resolve", new, 409, incident_id="different", **args)["code"] == "NEWER_STATE"
            assert not request(b, "resolve", new, **reject)["protection"]
            assert issue(sender)["actor_id"] == "sender1"
            assert not repo.pending()


@pytest.mark.parametrize(
    "path,method,station,blocked",
    [
        ("/edge/v1/scans", "POST", "ST-03", True),
        ("/edge/v1/scans/id/accept", "POST", "ST-03", True),
        ("/v1/shifts", "POST", "ST-03", True),
        ("/edge/v1/scans", "POST", "RC-02", False),
        ("/edge/v1/sessions/id/commands", "POST", "ST-03", False),
        ("/v1/exports", "POST", "", True),
        ("/v1/downloads/id", "GET", "", True),
        ("/appeal/preview", "GET", "", True),
        ("/appeal/download/id", "GET", "", True),
        ("/v1/evidence/id/holds", "POST", "", False),
        ("/v1/returns/id/view-grants", "POST", "", True),
        ("/workbench/cases", "GET", "", False),
    ],
)
def test_h06_affected_scope_gate(tmp_path, path, method, station, blocked):
    repo = Repository(tmp_path)
    h6.enforce(repo, station, path, method)
    repo.data["protection"] = dict(stations=["ST-03"])
    if blocked:
        with pytest.raises(Problem, match="RECONCILIATION_HOLD"):
            h6.enforce(repo, station, path, method)
    else:
        h6.enforce(repo, station, path, method)


@pytest.mark.parametrize("path", ["relative", "same", "inside", "parent", "backup", "subbackup"])
def test_h06_witness_directory_must_be_separate(tmp_path, path):
    home = tmp_path / "main"
    backup = tmp_path / "backup"
    folder = dict(
        relative="local",
        same=home,
        inside=home / "sub",
        parent=tmp_path,
        backup=backup,
        subbackup=backup / "sub",
    )
    with pytest.raises(Problem, match="WITNESS_LOCATION"):
        Repository(home, backup, witness_root=folder[path])

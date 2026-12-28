"""T18-02 on the authenticated, persistent product rather than engineering identities."""

import json
import os
from copy import deepcopy
from pathlib import Path

import pytest

from core.common import Problem, now, utc
from lab.replay import read
from pilot import fault_runtime
from pilot.persist_service import Repository, locked
from pilot.verify_report import verify
from tests.continuity_flow import create, receiving
from tests.identity_floor import get, post
from tests.identity_gateway import amend, send
from tests.storage_service import capture, order, users
from tests.switch_flow import STATE as SWITCH
from tests.switch_flow import act as change
from tests.test_service import key
from worker.bundle import sha
from worker.bundle import verify as verify_zip

STATE = "/fault/state"
STATUS = "/fault/status"
ACTION = "/fault/actions"
ALL = ["queue", "model", "graph", "stamp"]
REASON = "核实本机模拟故障和待处理材料"
RID = "R-01"


def act(client, state, op, code=200, **fields):
    if op != "report":
        fields.setdefault("reason", REASON)
    return post(client, ACTION, dict(action=op, revision=state["revision"], **fields), code)


def publish(name, data):
    if root := os.getenv("FAULT_REPORT"):
        p = Path(root) / "flow"
        p.mkdir(exist_ok=True, parents=True)
        (p / (name + ".json")).write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf8")


def intake(receiver):
    eid = receiving(receiver)
    view = get(receiver, "/floor/returns?eid=" + eid)
    lot = view["lots"][0]
    ack = post(
        receiver,
        "/v1/returns/R-01/receipts",
        dict(
            local_ticket_id=lot["ticket"],
            evidence_id=eid,
            mapping_version=lot["mapping"],
            hand_off_id="H-29",
            storage_slot="R-29",
            received_at=utc(now()),
            case_version=view["version"],
        ),
        201,
    )
    post(
        receiver,
        "/v1/returns/R-01/inspections",
        dict(
            case_version=ack["case_version"],
            evidence_id=eid,
            intake_id=ack["intake_id"],
            weight_version=lot["weight"],
            input_version=1,
            asset_ids=lot["assets"],
            condition_notes=["本机模拟收货"],
            observed_tracking="IN-9016",
            observed_seal=None,
            scope="FULL",
        ),
        202,
    )
    return eid


def package(env, lead, version, evidence):
    request = dict(read("02")["exchanges"][19]["body"], case_version=version, evidence_ids=evidence)
    task = post(lead, "/v1/exports", request, 202)
    assert env.exports.once()
    path = "/v1/exports/" + task["export_id"]
    job = get(lead, path)
    assert job["status"] == "READY", job
    grant = post(
        lead,
        path + "/grants",
        dict(export_version=job["version"], purpose="INTERNAL", recipient_ref="case-team", reason=REASON),
        201,
    )
    url = "/v1/downloads/" + grant["grant_id"]
    packet = lead.get(url)
    assert packet.status_code == 200 and sha(packet.content) == job["zip_sha256"]
    assert verify_zip(packet.content, env.exports.key.public_key())["files"]
    return url, packet.content


def test_h09_t18_02_manual_after_receipt_old_export_replay_and_recovery(tmp_path):
    with (
        locked(tmp_path),
        Repository(tmp_path).live() as env,
        users(env) as (admin, peer, service, sender),
        create(admin, "warehouse9", "SUPERVISOR") as lead,
        create(admin, "checker9", "RISK") as risk,
        create(admin, "receiver9", "RECEIVER") as receiver,
    ):
        order(service)
        shipped = capture(sender, admin)
        eid = intake(receiver)
        old = get(risk, "/workbench/cases/R-01")
        version = old["version"]
        assert version >= 3
        url, prior = package(env, lead, version, [shipped["id"], eid])
        first = get(admin, STATE)
        assert first["metrics"]["available"] and first["metrics"]["waiting"] == 1
        assert first["isolated"] == [] and first["blockers"] == []
        assert get(risk, STATUS)["isolated"] == []
        for role in (sender, service, risk, lead, receiver):
            assert role.get(STATE).status_code == 403
            assert act(role, first, "isolate", 403, components=ALL)["code"] == "ACCOUNT_DENIED"
        assist = "/v2/returns/R-01/assist"
        accepted = post(
            risk, assist + "/photos", dict(kind="OCR", case_version=version, previous=0, demo="match"), 202
        )
        assert accepted["status"] == "PENDING"
        stopped = act(admin, first, "isolate", components=ALL)
        assert stopped["isolated"] == ALL and stopped["metrics"]["manual"] == 1, stopped
        assert stopped["metrics"]["pending"] == 0
        assert act(peer, first, "isolate", 409, components=["model"])["code"] == "FAULT_STALE"
        restricted = get(service, STATUS)
        assert restricted["isolated"] == ALL and "rootadmin" not in str(restricted)
        assert set(restricted) == {"isolated", "now", "simulated", "assist_paused", "stamp_paused"}
        manual = get(risk, assist)["OCR"]
        assert manual["status"] == "MANUAL" and manual["task_id"] == accepted["task_id"]
        observed = post(
            risk,
            assist + "/confirm",
            dict(
                task_id=manual["task_id"],
                revision=manual["revision"],
                tracking="IN-9016",
                seal="F-28",
                reason=REASON,
            ),
        )
        assert observed["manual"]["actor"] == "checker9"
        assert get(risk, assist + "/graph")["nodes"]
        current = get(admin, STATE)
        assert current["metrics"]["manual"] == 0
        # Isolation alone must not invalidate the original, still authorized export.
        during = lead.get(url)
        assert during.status_code == 200 and during.content == prior
        assert verify_zip(during.content, env.exports.key.public_key())["files"]
        request = dict(
            case_version=version,
            action="REQUEST_INFO",
            reason=REASON,
            eval_id=(old["latest_eval"] or {}).get("eval_id"),
            evidence_ids=[eid],
        )
        many = key()
        path = "/v1/returns/R-01/reviews"
        result = send(risk, path, request, idem=many)
        assert result["status"] == "NEED_INFO" and result["version"] == version + 1
        assert send(risk, path, request, idem=many) == result
        # A later case version invalidates its grant; an already retained signed
        # copy remains verifiable. Never bypass withdrawal to demonstrate availability.
        revoked = lead.get(url)
        assert revoked.status_code == 409 and revoked.json()["code"] == "EXPORT_UNAVAILABLE", revoked.text
        assert verify_zip(prior, env.exports.key.public_key())["files"]
        proposal = act(admin, current, "probe", components=ALL)
        assert proposal["last"]["ok"], proposal
        ident = proposal["pending"]["id"]
        assert act(admin, proposal, "recover", 403, id=ident)["code"] == "FAULT_ACTOR"
        restored = act(peer, proposal, "recover", id=ident)
        assert restored["isolated"] == [] and restored["pending"] is None
        assert send(risk, path, request, idem=many) == result
        assert act(peer, proposal, "recover", 409, id=ident)["code"] == "FAULT_STALE"
        with env.app.state.db.transaction("DEMO") as c:
            writes = c.execute(
                "select count(*) n from case_action where return_id='R-01' and action='REQUEST_INFO'"
            ).fetchone()["n"]
            events = c.execute(
                "select count(*) n from outbox where resource_id='R-01' and event_type='REVIEW_REQUEST_INFO'"
            ).fetchone()["n"]
        assert writes == events == 1
        assert get(risk, "/workbench/cases/R-01")["version"] == version + 1
        packet = act(peer, restored, "report")
        assert verify(packet, restored["fingerprint"]) == packet["sha256"]
        assert not any(x in str(packet) for x in ("OUT-0081", "IN-9016", "O-2601", env.session))
        broken = deepcopy(packet)
        broken["report"]["isolated"] = ["queue"]
        with pytest.raises(Problem):
            verify(broken, restored["fingerprint"])
        publish("pin", dict(fingerprint=restored["fingerprint"]))
        publish("recovered", packet)
        publish(
            "manual",
            dict(
                simulated=True,
                old_package_sha256=sha(prior),
                verified=True,
                superseded_grant=revoked.status_code,
                version_before=version,
                version_after=result["version"],
                review_writes=writes,
                review_events=events,
                manual=manual["status"],
                result=result["status"],
            ),
        )


def test_h09_restart_keeps_gates_invalidates_request_and_rechecks_approval(tmp_path, monkeypatch):
    with locked(tmp_path):
        with Repository(tmp_path).live() as env, users(env) as (a, b, service, sender):
            initial = get(a, STATE)
            assert a.get(STATE + "?tenant=any").status_code == 422
            assert a.get("/fault/other").status_code == 422
            assert sender.get(STATUS).status_code == 403
            assert act(a, initial, "isolate", 422, components=ALL, actor="fake")["code"] == "FIELDS"
            hold = act(a, initial, "isolate", components=["queue", "stamp"])
            saved = act(a, hold, "probe", components=["queue"])
            assert saved["pending"], saved
            assert not get(service, STATUS)["assist_paused"]
        with Repository(tmp_path).live() as env, users(env) as (a, b, service, sender):
            state = get(b, STATE)
            assert state["isolated"] == ["queue", "stamp"] and state["pending"] is None
            assert state["events"][0]["action"] == "restart"
            assert act(b, state, "recover", 409, id=saved["pending"]["id"])["code"] == "FAULT_STALE"
            sw = change(a, get(a, SWITCH), "pause", scope="assist")
            assert get(service, STATUS)["assist_paused"]
            assert act(b, state, "probe", 409, components=["queue"])["code"] == "FAULT_ASSIST"
            p = act(a, state, "probe", components=["stamp"])
            assert p["pending"], p
            partial = act(b, p, "recover", id=p["pending"]["id"])
            assert partial["isolated"] == ["queue"]
            assert get(service, STATUS)["assist_paused"]
            change(b, sw, "resume", scope="assist")
            p = act(a, partial, "probe", components=["queue"])
            with monkeypatch.context() as m:
                m.setattr(fault_runtime, "probe", lambda *_: False)
                rejected = act(b, p, "recover", id=p["pending"]["id"])
            assert not rejected["pending"] and not rejected["last"]["ok"]
            assert rejected["isolated"] == ["queue"]
            next_request = act(a, rejected, "probe", components=["queue"])
            amend(b, "rootadmin", enabled=False)
            ident = next_request["pending"]["id"]
            assert act(b, next_request, "recover", 409, id=ident)["code"] == "FAULT_CHANGED"
            final = act(b, next_request, "cancel", id=ident)
            assert final["isolated"] == ["queue"] and not final["pending"]
            assert verify(act(b, final, "report"), final["fingerprint"])


def test_h09_persistent_stamp_requires_lead_and_explicit_retry(tmp_path, monkeypatch):
    from phase3 import timeproof, timeproof_legacy
    from tests.p3_runtime import dependencies_down

    with (
        locked(tmp_path),
        Repository(tmp_path).live() as env,
        users(env) as (admin, peer, service, sender),
        create(admin, "leader9", "SUPERVISOR") as lead,
        create(admin, "risk9", "RISK") as risk,
    ):
        order(service)
        record = capture(sender, admin)
        eid = record["id"]
        base = "/v3/timeproof"
        url = base + "?evidence_id=" + eid
        submit = dict(action="submit", evidence_id=eid)
        retry = dict(action="retry", evidence_id=eid)
        for actor in (service, risk, admin, sender):
            assert actor.get(url).status_code == 403
            send(actor, base, submit, 403, "ACCESS_DENIED")
        for op in ("timeout", "verify", "mismatch"):
            send(lead, base, dict(submit, action=op), 403, "ACCESS_DENIED")
        send(lead, base, dict(submit, tenant="other"), 403, "ACCESS_DENIED")
        assert lead.get(url + "&evidence_id=legacy-10").status_code == 422
        assert lead.get(base + "/" + eid + "/bundle").status_code == 403
        before = get(lead, url)
        assert before["source"]["receipt_id"] == record["receipt"]["receipt_id"]
        assert before["source"]["manifest_sha256"] == record["receipt"]["manifest_sha256"]
        assert before["state"] == "INTERNAL_ONLY" and not get(lead, STATUS)["stamp_paused"]
        req = send(lead, base, submit)
        assert req["state"] == "QUEUED"
        with monkeypatch.context() as m:
            m.setattr(env.timeproof.tsa, "issue", dependencies_down)
            with env.freeze:
                assert timeproof.run_once(env)
            state = get(admin, STATE)
            assert state["isolated"] == ["stamp"] and state["metrics"]["stamps"] == 1
            assert get(lead, STATUS)["stamp_paused"]
            # Exclude even the latest receipt from the recent window. The original
            # pending item must still be selectable and its scope rechecked.
            monkeypatch.setattr(timeproof_legacy, "RECENT_LIMIT", 0)
            waiting = get(lead, base)
            assert waiting["outstanding"] == {eid: "TSA_PENDING"}
            assert waiting["sources"] == [eid, timeproof_legacy.DEMO_ID]
            send(lead, base, retry, 409, "FAULT_ISOLATED")
            bad = act(admin, state, "probe", components=["stamp"])
            assert not bad["pending"] and not bad["last"]["ok"]
        p = act(admin, bad, "probe", components=["stamp"])
        assert p["pending"]
        restored = act(peer, p, "recover", id=p["pending"]["id"])
        assert not restored["isolated"] and not get(lead, STATUS)["stamp_paused"]
        with env.freeze:
            assert not timeproof.run_once(env)
        stalled = get(lead, url)
        assert stalled["state"] == "TSA_PENDING" and stalled["proof"] is None
        assert stalled["attempts"] == 1 and stalled["request_id"] == req["request_id"]
        token = key()
        accepted = send(lead, base, retry, idem=token)
        assert accepted["request_id"] == req["request_id"] and accepted["state"] == "QUEUED"
        assert send(lead, base, retry, idem=token)["request_id"] == req["request_id"]
        with env.freeze:
            assert timeproof.run_once(env)
            assert not timeproof.run_once(env)
        proof = get(lead, url)
        assert proof["outstanding"] == {} and eid in proof["sources"]
        assert get(lead, base)["sources"] == [timeproof_legacy.DEMO_ID]
        assert proof["state"] == "VERIFIED_SIMULATION" and proof["proof"] and not proof["third_party"]
        assert proof["attempts"] == 2 and proof["request_id"] == req["request_id"]
        assert get(admin, STATE)["metrics"]["stamps"] == 0
        send(lead, base, retry, 409, "TSA_NOT_RETRYABLE")
        publish(
            "stamp",
            dict(
                simulated=True,
                pending=stalled["state"],
                restored=proof["state"],
                attempts=proof["attempts"],
                same_request=True,
                automatic_retry=False,
                third_party=False,
            ),
        )

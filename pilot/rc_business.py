"""One authenticated, simulated RC-02 return with no external endpoint or refund action."""

import re
import secrets
import sqlite3
import time
from contextlib import ExitStack
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx
import psycopg

from core.common import Problem, now, utc
from lab.replay import read
from lab.server import serve
from pilot import field_lane as lane
from pilot import rc_capture
from pilot.field_record import require
from pilot.persist_check import crosscheck
from pilot.persist_service import Repository, locked
from pilot.rc_business_media import CUSTODY, MAPPING, RECEIVER, STATION, TICKET, TRACKING, ReturnSource
from pilot.verify_report import verify as verify_trial

DEVICE = "/lab/device?station=" + STATION
ARCHIVE = "/lab/archive?station=" + STATION
NOTE = "隔离演练，模拟验货和拆包，未核实实物状况"
STEPS = (
    "ISOLATED_WORKSPACE",
    "RETURN_ORDER",
    "STATION_CHECK",
    "DUAL_APPROVAL",
    "SHIFT_TICKET",
    "SCAN_REPLAY",
    "CUSTODY",
    "LOCK_TARE",
    "SIMULATED_UNPACK",
    "SEAL",
    "RECEIPT_REPLAY",
    "RETURN_INTAKE",
    "SIMULATED_INSPECTION",
    "LIMIT_BLOCK",
    "CLOSED_REPORT",
    "RECONCILED",
    "EXPORT",
    "CLEANUP",
    "OFFLINE_VERIFY",
)


def _post(client, path, body, status=200, key=None):
    cmd = key or body.get("command_id") or str(uuid4())
    response = client.post(path, json=body, headers={"Idempotency-Key": cmd})
    if response.status_code != status:
        code = "UNEXPECTED_RESPONSE"
        if response.headers.get("content-type", "").startswith("application/json"):
            code = response.json().get("code", code)
        raise Problem(response.status_code, code)
    return response.json()


def _team(env, url, stack):
    def browser():
        return stack.enter_context(
            httpx.Client(
                base_url=url,
                timeout=90,
                trust_env=False,
                headers={"X-Workbench": "1", "Sec-Fetch-Site": "same-origin", "Origin": url},
            )
        )

    def password():
        return secrets.token_hex(16) + "!Aa8"

    admin = browser()
    _post(
        admin,
        "/identity/setup",
        dict(code=env.accounts.bootstrap, username="fieldadmin", display="演练管理", password=password()),
    )
    admin.headers["X-User"] = "fieldadmin"

    def member(name, role):
        initial = password()
        _post(
            admin,
            "/identity/create",
            dict(
                username=name,
                display=name,
                password=initial,
                roles=[role],
                reason=lane.REASON,
                expires_at=None,
            ),
        )
        h = browser()
        _post(h, "/identity/login", dict(username=name, password=initial))
        h.headers["X-User"] = name
        user = _post(h, "/identity/password", dict(current=initial, password=password()))
        require(not user["must_change"] and user["username"] == name, "RC_IDENTITY")
        return h

    desk = member("fielddesk", "SERVICE")
    events = read("02")["exchanges"]
    order = events[0]["body"]
    case = dict(events[7]["body"], occurred_at=utc(now()), deadline_at=utc(now() + timedelta(days=1)))
    require(
        order["order_id"] == case["order_id"] == lane.ORDER
        and case["return_id"] == MAPPING["return_id"]
        and case["expected_tracking"] == [TRACKING]
        and case["kind"] == "RETURN_REFUND",
        "RC_FIXTURE",
    )
    require(_post(desk, "/v1/orders/events", order)["status"] == "APPLIED", "RC_ORDER")
    require(_post(desk, "/v1/returns", case, 201)["status"] == "WAIT_RETURN", "RC_EXPECTED_RETURN")
    member("fieldbackup", "RECEIVER")
    h = member(RECEIVER, "RECEIVER")
    h.headers["X-Station"] = STATION
    return h, member("fieldlead", "SUPERVISOR"), member("fieldpeer", "SUPERVISOR")


def _permit(h, lead, peer, steps, proof):
    state = lane._get(lead, lane.STATE)
    require(
        state["simulated"]
        and not state["production_open"]
        and not state["field_signed"]
        and not state["controlled"]
        and state["orders"] == [lane.ORDER],
        "RC_SCOPE",
    )
    start = now() - timedelta(minutes=1)
    pending = lane._trial(
        lead,
        state,
        "create",
        station=STATION,
        primary=RECEIVER,
        backup="fieldbackup",
        reviewers=["fielddesk"],
        orders=[lane.ORDER],
        limit=1,
        start=utc(start),
        end=utc(start + timedelta(hours=2)),
        minutes=10,
        reserve=20,
    )
    require(lane._trial(lead, pending, "approve", 403)["code"] == "TRIAL_ACTOR", "RC_SELF_APPROVAL")
    approved = lane._trial(peer, pending, "approve")
    batch = approved["batches"][0]
    require(
        batch["status"] == "APPROVED"
        and batch["actor"] == "fieldlead"
        and batch["reviewer"] == "fieldpeer"
        and approved["controlled"] == [STATION]
        and batch["orders"] == [lane.ORDER]
        and batch["remaining"] == batch["limit"] == 1,
        "RC_APPROVAL",
    )
    proof["batch_id"] = batch["id"]
    steps.append("DUAL_APPROVAL")
    shift = lane._get(h, "/lab/state")["shift"][STATION]
    require(_post(h, "/v1/shifts", shift, 409)["code"] == "TRIAL_SHIFT", "RC_EARLY_TICKET")
    checked = lane._trial(h, approved, "checkin")
    require(checked["lanes"][STATION]["allowed"], "RC_CHECKIN")
    granted = _post(h, "/v1/shifts", shift, 201)["body"]
    require(granted["actor_id"] == RECEIVER and granted["station_id"] == STATION, "RC_TICKET")
    steps.append("SHIFT_TICKET")
    return approved, granted["shift_ticket_id"]


def _scan(h, ticket, label):
    return dict(
        command_id=str(uuid4()),
        station_version=lane._get(h, lane.STATION_STATE)["station_version"],
        shift_ticket_id=ticket,
        scan_value=TRACKING,
        source="GUN",
        purpose="RETURN",
        unreadable_reason=None,
        local_ticket_id=label,
    )


def _start(h, ticket):
    scan = _scan(h, ticket, TICKET)
    first = _post(h, lane.SCANS, scan, 202)
    sid = first["session_id"]
    require(sid and _post(h, lane.SCANS, scan, 202) == first, "RC_DUPLICATE_SCAN")
    until = time.monotonic() + 15
    while time.monotonic() < until:
        state = lane._get(h, DEVICE)
        active = state["active"]
        if active and active["state"] == "RECORDING" and state.get("matched"):
            hit = state["matched"]
            require(
                active["session_id"] == sid
                and not hit["truncated"]
                and len(hit["candidates"]) == 1
                and all(
                    hit["candidates"][0][k] == MAPPING[k] for k in ("order_id", "package_id", "return_id")
                )
                and len(active["views"]) == 2
                and all(v["writing"] for v in active["views"]),
                "RC_MAPPING",
            )
            return sid
        time.sleep(0.05)
    raise ValueError("RC_CAPTURE_TIMEOUT")


def _entry(h):
    items = lane._get(h, ARCHIVE)["rows"]
    require(len(items) == 1 and items[0]["ticket"] == TICKET, "RC_ARCHIVE")
    return items[0]


def _seal(h, ticket, sid, net, steps, proof):
    path = "/edge/v1/sessions/" + sid
    lane._command(h, path, ticket, "SEAL", weight_version=2, seal_ref="RETURN-SEAL")
    item = _entry(h)
    require(
        lane._get(h, path)["state"] == item["state"] == "SEALED"
        and item["binding"] == MAPPING
        and not item["gaps"]
        and not item["issues"]
        and not item["receipt"]
        and item["weight"] == net
        and {x["view"] for x in item["parts"] if x["role"] == "VIDEO" and not x["source"]}
        == {"top", "side"},
        "RC_SEAL",
    )
    proof.update(evidence_id=item["id"], manifest_sha256=item["digest"], assets=len(item["parts"]))
    steps.append("SEAL")
    path = "/lab/archive/" + item["id"] + "?station=" + STATION
    require(_post(h, path, {})["state"] == "VERIFIED", "RC_TRANSFER")
    saved = _entry(h)
    receipt = saved["receipt"]
    remote = saved["remote"]
    require(
        saved["verified"]
        and receipt["evidence_id"] == item["id"]
        and receipt["manifest_sha256"] == item["digest"]
        and remote["integrity"] == "VERIFIED"
        and remote["binding"] == "BOUND"
        and remote["completeness"] == "COMPLETE"
        and not remote["missing_items"],
        "RC_RECEIPT",
    )
    require(
        _post(h, path, {})["state"] == "VERIFIED" and _entry(h)["receipt"] == receipt, "RC_RECEIPT_REPLAY"
    )
    proof["receipt_id"] = receipt["receipt_id"]
    steps.append("RECEIPT_REPLAY")


def _intake(h, steps, proof):
    eid = proof["evidence_id"]
    path = "/floor/returns?eid=" + eid
    view = lane._get(h, path)
    (lot,) = view["lots"]
    require(
        view["return_id"] == MAPPING["return_id"]
        and view["order_id"] == lane.ORDER
        and lot["id"] == eid
        and lot["ticket"] == TICKET
        and lot["custody"] == CUSTODY
        and not lot["intake"]
        and lot["mapping"] == 1
        and lot["bound"]
        and not lot["missing"]
        and lot["weight"] == 2
        and lot["net"] == proof["net_g"],
        "RC_CUSTODY",
    )
    entry = dict(
        local_ticket_id=TICKET,
        evidence_id=eid,
        mapping_version=1,
        hand_off_id=CUSTODY["hand_off_id"],
        storage_slot=CUSTODY["slot"],
        received_at=utc(now()),
        case_version=view["version"],
    )

    def repeat(target, body, status):
        key = str(uuid4())
        value = _post(h, target, body, status, key)
        require(_post(h, target, body, status, key) == value, "RC_REPLAY")
        return value

    ack = repeat("/v1/returns/R-01/receipts", entry, 201)
    proof.update(
        return_id=MAPPING["return_id"],
        intake_id=ack["intake_id"],
        inspection_simulated=True,
        opening_simulated=True,
        components_simulated=True,
    )
    steps.append("RETURN_INTAKE")
    inspect = dict(
        case_version=ack["case_version"],
        evidence_id=eid,
        intake_id=ack["intake_id"],
        weight_version=2,
        input_version=1,
        asset_ids=lot["assets"],
        condition_notes=[NOTE],
        observed_tracking=TRACKING,
        observed_seal=None,
        scope="FULL",
    )
    result = repeat("/v1/returns/R-01/inspections", inspect, 202)
    after = lane._get(h, path)
    (latest,) = after["lots"]
    require(
        result["status"] == "MANUAL"
        and not result["alert_flags"]
        and after["status"] == "IN_REVIEW"
        and latest["intake"] == ack["intake_id"]
        and len(latest["history"]) == 1
        and latest["history"][0]["notes"] == [NOTE],
        "RC_INSPECTION",
    )
    proof.update(
        inspect_id=result["inspect_id"], inspection_status=result["status"], case_status=after["status"]
    )
    steps.append("SIMULATED_INSPECTION")
    return dict(receipt=entry, ack=ack, inspection=inspect, result=result, case=after)


def _exercise(source, env, url, stack, steps, proof):
    h, lead, peer = _team(env, url, stack)
    steps.append("RETURN_ORDER")
    check = _post(h, DEVICE + "&action=check", {})
    require(not check["issues"] and not check["backlog"], "RC_STATION")
    steps.append("STATION_CHECK")
    batch, ticket = _permit(h, lead, peer, steps, proof)
    source.attach(env, proof["batch_id"])
    sid = _start(h, ticket)
    proof.update(session_id=sid, shift_ticket_id=ticket)
    steps.append("SCAN_REPLAY")
    device = DEVICE + "&sid=" + sid + "&action="
    _post(h, device + "outside", CUSTODY)
    steps.append("CUSTODY")
    grams = source.report["serial"]["locked_g"]
    net = lane._weigh(env, h, ticket, sid, grams, source)
    proof.update(locked_g=grams, tare_g=sum(lane.TARE.values()), net_g=net)
    steps.append("LOCK_TARE")
    _post(h, device + "unpack", {})
    _post(h, device + "components", dict(goods_g=net))
    steps.append("SIMULATED_UNPACK")
    _seal(h, ticket, sid, net, steps, proof)
    intake = _intake(h, steps, proof)
    second = _scan(h, ticket, "RETURN-TWO")
    blocked = _post(h, lane.SCANS, second, 409)["code"]
    require(blocked == "TRIAL_LIMIT", "RC_LIMIT")
    proof.update(next_blocked=blocked)
    steps.append("LIMIT_BLOCK")
    closed = lane._trial(lead, lane._get(lead, lane.STATE), "close")
    row = closed["batches"][0]
    require(
        row["id"] == proof["batch_id"]
        and row["status"] == "CLOSED"
        and row["used"] == 1
        and row["remaining"] == 0,
        "RC_CLOSE",
    )
    packet = lane._trial(peer, closed, "report")
    require(packet["report"]["batch"]["id"] == row["id"], "RC_BATCH")
    proof.update(used=1, remaining=0, report_sha256=verify_trial(packet, batch["fingerprint"]))
    steps.append("CLOSED_REPORT")
    with env.freeze:
        result = crosscheck(env)
    require(
        result["orders"]
        == result["cases"]
        == result["receipts"]
        == result["evidence"]
        == result["edge"]["sealed"]
        == result["edge"]["verified"]
        == 1
        and not any(result["edge"][k] for k in ("pending", "quarantined", "waiting")),
        "RC_BALANCE",
    )
    proof.update(receipts=1, pending=0)
    steps.append("RECONCILED")
    return packet, intake


def _run(source, steps, proof):
    with TemporaryDirectory(prefix="ship-return-") as directory:
        home = Path(directory)
        with locked(home), Repository(home).live() as env, serve(env.app) as url, ExitStack() as stack:
            steps.append("ISOLATED_WORKSPACE")
            packet, intake = _exercise(source, env, url, stack, steps, proof)
            from pilot.rc_business_proof import collect

            collect(source, proof, packet, intake)
            steps.append("EXPORT")
    steps.append("CLEANUP")


def _reason(exc):
    if isinstance(exc, Problem):
        code = exc.code
    elif isinstance(exc, (ValueError, lane._Stopped)):
        code = str(exc)
    elif isinstance(exc, httpx.TimeoutException):
        return "RC_GATEWAY_TIMEOUT"
    elif isinstance(exc, httpx.HTTPError):
        return "RC_GATEWAY_IO"
    elif isinstance(exc, (psycopg.Error, sqlite3.Error)):
        return "RC_DATABASE_IO"
    elif isinstance(exc, OSError):
        return "RC_STORAGE_IO"
    else:
        return "RC_RUNTIME"
    if not isinstance(code, str) or not re.fullmatch("[A-Z][A-Z0-9_]{1,47}", code):
        return "RC_RUNTIME"
    # Only expose fixed internal namespaces and known acquisition errors. A
    # driver's ValueError may contain the device serial, even in uppercase.
    if code.startswith(("RC_", "LANE_", "TRIAL_", "IMPORT_")) or code in {
        "INVALID_RETURN_EVIDENCE",
        "NOT_NEW",
        "EXISTS",
        "INPUT_SCOPE",
        "PROFILE_MISMATCH",
        "SCAN_MISMATCH",
        "CLIP_DIGEST",
        "CLIP_SIZE",
        "CLIP_MARKER",
        "UNSAFE_PATH",
        "UNSAFE_FILE",
        "UNEXPECTED_RESPONSE",
        "SERVER_BYTES",
        "SERVER_ORIGINAL",
        "SERVER_EXPORT",
        "NO_RESPONSIBLE_STAFF",
        "STATION_BUSY",
        "SHIFT_REQUIRED",
        "TICKET_USED",
    }:
        return code
    return "RC_RUNTIME"


def bind(folder: Path, report: dict) -> dict:
    """Only a complete, validated new RC-02 sample is eligible for a one-parcel batch."""
    result = dict(
        passed=False,
        issues=[],
        station=STATION,
        simulated=True,
        field_signed=False,
        production_open=False,
        steps=[],
        evidence={},
    )
    steps, proof = result["steps"], result["evidence"]
    source = None
    try:
        snapshot = deepcopy(report)
        require(snapshot.get("lane") is None and not snapshot["issues"], "NOT_NEW")
        source_hash = rc_capture.validate(folder, snapshot)
        dest = folder / "evidence"
        require(not dest.exists() and not dest.is_symlink() and not dest.is_junction(), "EXISTS")
        source = ReturnSource(folder, snapshot, source_hash)
        _run(source, steps, proof)
        steps.append("OFFLINE_VERIFY")
        result["passed"] = True
        verify(folder, report, result)
    except Exception as exc:
        if steps and steps[-1] == "OFFLINE_VERIFY":
            steps.pop()
        result["passed"] = False
        code = _reason(exc)
        phase = STEPS[len(steps)] if source else "ORIGINAL_INPUT"
        result["issues"] = [source.error if source and source.error else code, "FAILED_" + phase]
    return result


def verify(folder: Path, report: dict, lane: dict) -> bool:
    from pilot.rc_business_proof import verify_return

    try:
        verify_return(folder, report, lane)
    except Exception as exc:
        raise ValueError("INVALID_RETURN_EVIDENCE") from exc
    return True

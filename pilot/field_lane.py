"""Single simulated H08 shipment. No profile, URL, file, device or user supplied by the caller."""

import secrets
import time
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx

from core.common import now, utc
from edge.runtime import transaction
from edge.scale.service import TRACE, replay
from lab.replay import read
from lab.server import serve
from pilot.devices import LIMIT_G
from pilot.persist_check import crosscheck
from pilot.persist_service import Repository, locked
from pilot.verify_report import verify

STATION = "ST-03"
ORDER = "O-2601"
REFERENCE_G = 2280
TARE = dict(packaging_g=180, ice_g=300, other_tare_g=0)
REASON = "单工位模拟包裹限量复验"
STATE = "/trial/state"
DEVICE = "/lab/device?station=" + STATION
STATION_STATE = "/edge/v1/station"
SCANS = "/edge/v1/scans"
STEPS = (
    "ISOLATED_WORKSPACE",
    "STATION_CHECK",
    "DUAL_APPROVAL",
    "SHIFT_TICKET",
    "SCAN_REPLAY",
    "LOCK_TARE",
    "SEAL",
    "RECEIPT_REPLAY",
    "LIMIT_BLOCK",
    "CLOSED_REPORT",
    "RECONCILED",
    "CLEANUP",
)


class _Stopped(Exception):
    """Only fixed codes leave the disposable environment."""


def _check(ok, code):
    if not ok:
        raise _Stopped(code)


def _post(client, path, body, status=200):
    key = body.get("command_id") or str(uuid4())
    r = client.post(path, json=body, headers={"Idempotency-Key": key})
    _check(r.status_code == status, "LANE_HTTP")
    return r.json()


def _get(client, path):
    return client.get(path).raise_for_status().json()


def _team(env, url, stack):
    def browser():
        return stack.enter_context(
            httpx.Client(
                base_url=url,
                timeout=60,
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
        temporary = password()
        _post(
            admin,
            "/identity/create",
            dict(
                username=name,
                display=name,
                password=temporary,
                roles=[role],
                reason=REASON,
                expires_at=None,
            ),
        )
        h = browser()
        _post(h, "/identity/login", dict(username=name, password=temporary))
        h.headers["X-User"] = name
        result = _post(h, "/identity/password", dict(current=temporary, password=password()))
        _check(not result["must_change"] and result["username"] == name, "LANE_IDENTITY")
        return h

    service = member("fielddesk", "SERVICE")
    event = read("02")["exchanges"][0]["body"]
    _check(
        event["order_id"] == ORDER
        and event["packages"][0]["tracking_no"] == "OUT-0081"
        and _post(service, "/v1/orders/events", event)["status"] == "APPLIED",
        "LANE_ORDER",
    )
    member("fieldbackup", "PACKER")
    operator = member("fieldship", "PACKER")
    operator.headers["X-Station"] = STATION
    return operator, member("fieldlead", "SUPERVISOR"), member("fieldpeer", "SUPERVISOR")


def _trial(client, state, action, status=200, **fields):
    if action != "create":
        fields["id"] = state["batches"][0]["id"]
    if action != "report":
        fields["reason"] = REASON
    return _post(
        client, "/trial/actions", dict(action=action, revision=state["revision"], **fields), status
    )


def _approve(lead, peer):
    st = _get(lead, STATE)
    _check(
        st["simulated"] is True
        and not st["production_open"]
        and not st["field_signed"]
        and not st["controlled"]
        and st["orders"] == [ORDER],
        "LANE_SCOPE",
    )
    start = now() - timedelta(minutes=1)
    pending = _trial(
        lead,
        st,
        "create",
        station=STATION,
        primary="fieldship",
        backup="fieldbackup",
        reviewers=["fielddesk"],
        orders=[ORDER],
        limit=1,
        start=utc(start),
        end=utc(start + timedelta(hours=2)),
        minutes=10,
        reserve=20,
    )
    _check(_trial(lead, pending, "approve", 403)["code"] == "TRIAL_ACTOR", "LANE_SELF_APPROVAL")
    approved = _trial(peer, pending, "approve")
    b = approved["batches"][0]
    _check(
        b["status"] == "APPROVED"
        and b["actor"] == "fieldlead"
        and b["reviewer"] == "fieldpeer"
        and approved["controlled"] == [STATION]
        and b["orders"] == [ORDER]
        and b["remaining"] == b["limit"] == 1,
        "LANE_APPROVAL",
    )
    return approved


def _permit(h, approved):
    shift = _get(h, "/lab/state")["shift"][STATION]
    _check(_post(h, "/v1/shifts", shift, 409)["code"] == "TRIAL_SHIFT", "LANE_EARLY_TICKET")
    checked = _trial(h, approved, "checkin")
    _check(checked["lanes"][STATION]["allowed"], "LANE_CHECKIN")
    granted = _post(h, "/v1/shifts", shift, 201)["body"]
    _check(granted["actor_id"] == "fieldship" and granted["station_id"] == STATION, "LANE_TICKET")
    return granted["shift_ticket_id"]


def _scan(h, ticket, tracking, label):
    return dict(
        command_id=str(uuid4()),
        station_version=_get(h, STATION_STATE)["station_version"],
        shift_ticket_id=ticket,
        scan_value=tracking,
        source="GUN",
        purpose="SHIPMENT",
        unreadable_reason=None,
        local_ticket_id=label,
    )


def _start(h, ticket, tracking):
    scan = _scan(h, ticket, tracking, "FIELD-ONE")
    first = _post(h, SCANS, scan, 202)
    sid = first["session_id"]
    _check(sid and first == _post(h, SCANS, scan, 202), "LANE_DUPLICATE_SCAN")
    until = time.monotonic() + 6
    while time.monotonic() < until:
        device = _get(h, DEVICE)
        active = device["active"]
        if active and active["state"] == "RECORDING" and device.get("matched"):
            hit = device["matched"]
            _check(
                active["session_id"] == sid
                and not hit["truncated"]
                and [r["order_id"] for r in hit["candidates"]] == [ORDER]
                and len(active["views"]) == 2
                and all(v["writing"] for v in active["views"]),
                "LANE_MAPPING",
            )
            return sid
        time.sleep(0.05)
    raise _Stopped("LANE_CAPTURE_TIMEOUT")


def _command(h, path, ticket, action, **fields):
    return _post(
        h,
        path + "/commands",
        dict(
            command_id=str(uuid4()),
            shift_ticket_id=ticket,
            action=action,
            controller_epoch=_get(h, STATION_STATE)["controller_epoch"],
            session_version=_get(h, path)["session_version"],
            **fields,
        ),
        202,
    )


def _weigh(env, h, ticket, sid, grams, source=None):
    if source is not None:
        source.weigh(sid)
    else:
        # Standalone H01/H02 rehearsal uses simulated gross samples.
        trace = [g + grams - REFERENCE_G for g in TRACE]
        with transaction(env.edge) as db:
            replay(db, sid, "standard", TARE, gross_trace=trace)
    path = "/edge/v1/sessions/" + sid
    _command(h, path, ticket, "SET_TARE", **TARE, tare_record_id=str(uuid4()))
    status = _get(h, path)
    _check(
        status["weight_version"] == 2
        and status["locked_g"] == grams
        and status["net_g"] == grams - sum(TARE.values()),
        "LANE_WEIGHT",
    )
    return int(status["net_g"])


def _archive(h):
    items = _get(h, "/lab/archive?station=" + STATION)["rows"]
    _check(len(items) == 1 and items[0]["ticket"] == "FIELD-ONE", "LANE_ARCHIVE_COUNT")
    return items[0]


def _seal(h, sid, ticket, net):
    path = "/edge/v1/sessions/" + sid
    _command(h, path, ticket, "SEAL", weight_version=2, seal_ref="FIELD-SEAL")
    entry = _archive(h)
    _check(
        _get(h, path)["state"] == entry["state"] == "SEALED"
        and entry["binding"]["order_id"] == ORDER
        and entry["weight"] == net
        and not entry["gaps"]
        and not entry["issues"]
        and not entry["receipt"]
        and {x["view"] for x in entry["parts"] if x["role"] == "VIDEO" and not x["source"]}
        == {"top", "side"},
        "LANE_SEAL",
    )
    return entry


def _receipt(h, entry):
    path = "/lab/archive/" + entry["id"] + "?station=" + STATION
    _check(_post(h, path, {})["state"] == "VERIFIED", "LANE_TRANSFER")
    item = _archive(h)
    receipt = item["receipt"]
    _check(
        item["verified"]
        and receipt
        and receipt["evidence_id"] == entry["id"]
        and receipt["manifest_sha256"] == entry["digest"]
        and item["remote"]["integrity"] == "VERIFIED"
        and item["remote"]["binding"] == "BOUND"
        and item["remote"]["completeness"] == "COMPLETE"
        and not item["remote"]["missing_items"],
        "LANE_RECEIPT",
    )
    _check(_post(h, path, {})["state"] == "VERIFIED", "LANE_REPLAY")
    repeated = _archive(h)
    _check(repeated["verified"] and repeated["receipt"] == receipt, "LANE_RECEIPT_CHANGED")
    return receipt["receipt_id"]


def _exercise(env, url, stack, tracking, grams, steps, evidence, source=None):
    h, lead, peer = _team(env, url, stack)
    check = _post(h, DEVICE + "&action=check", {})
    _check(not check["issues"] and check["backlog"] == 0, "LANE_STATION")
    steps.append("STATION_CHECK")
    batch = _approve(lead, peer)
    evidence["batch_id"] = batch["batches"][0]["id"]
    steps.append("DUAL_APPROVAL")
    ticket = _permit(h, batch)
    steps.append("SHIFT_TICKET")
    if source is not None:
        source.attach(env, batch["batches"][0]["id"])
    sid = _start(h, ticket, tracking)
    evidence["session_id"] = sid
    steps.append("SCAN_REPLAY")
    net = _weigh(env, h, ticket, sid, grams, source)
    evidence.update(locked_g=grams, tare_g=sum(TARE.values()), net_g=net)
    steps.append("LOCK_TARE")
    entry = _seal(h, sid, ticket, net)
    evidence.update(evidence_id=entry["id"], manifest_sha256=entry["digest"], assets=len(entry["parts"]))
    steps.append("SEAL")
    evidence["receipt_id"] = _receipt(h, entry)
    steps.append("RECEIPT_REPLAY")
    second = _scan(h, ticket, tracking, "FIELD-TWO")
    blocked = _post(h, SCANS, second, 409)["code"]
    _check(blocked == "TRIAL_LIMIT", "LANE_LIMIT")
    evidence["next_blocked"] = blocked
    steps.append("LIMIT_BLOCK")
    closed = _trial(lead, _get(lead, STATE), "close")
    row = closed["batches"][0]
    _check(
        row["id"] == evidence["batch_id"]
        and row["status"] == "CLOSED"
        and row["used"] == 1
        and row["remaining"] == 0,
        "LANE_CLOSE",
    )
    packet = _trial(peer, closed, "report")
    _check(packet["report"]["batch"]["id"] == row["id"], "LANE_BATCH")
    evidence.update(
        used=row["used"],
        remaining=row["remaining"],
        report_sha256=verify(packet, batch["fingerprint"]),
    )
    steps.append("CLOSED_REPORT")
    with env.freeze:
        result = crosscheck(env)
    _check(
        result["orders"]
        == result["receipts"]
        == result["evidence"]
        == result["edge"]["sealed"]
        == result["edge"]["verified"]
        == 1
        and not any(result["edge"][k] for k in ("pending", "quarantined", "waiting")),
        "LANE_COUNT",
    )
    evidence.update(receipts=result["receipts"], pending=result["edge"]["pending"])
    if source is not None:
        source.collect(evidence, packet)
    steps.append("RECONCILED")


def run_lane(tracking: str, locked_g: int, *, _source=None) -> dict:
    """Check a fixed synthetic label and parcel. Reject any other input before starting a DB."""
    steps: list[str] = []
    evidence: dict = {}
    issues: list[str] = []
    try:
        _check(type(tracking) is str and tracking == "OUT-0081", "LANE_LABEL")
        _check(type(locked_g) is int and abs(locked_g - REFERENCE_G) <= LIMIT_G, "LANE_GROSS")
        with TemporaryDirectory(prefix="ship-field-") as directory:
            home = Path(directory)
            with locked(home), Repository(home).live() as env, serve(env.app) as url, ExitStack() as stack:
                steps.append("ISOLATED_WORKSPACE")
                _exercise(env, url, stack, tracking, locked_g, steps, evidence, _source)
        steps.append("CLEANUP")
        _check(tuple(steps) == STEPS, "LANE_INCOMPLETE")
    except _Stopped as exc:
        issues.append(str(exc))
    except Exception:
        # Driver, gateway and storage errors may contain local paths, payloads or credentials.
        issues.append("LANE_RUNTIME")
    if issues and issues[0] not in {"LANE_LABEL", "LANE_GROSS"} and len(steps) < len(STEPS):
        issues.append("FAILED_" + STEPS[len(steps)])
    return dict(
        passed=not issues,
        simulated=True,
        field_signed=False,
        production_open=False,
        station=STATION,
        issues=issues,
        steps=steps,
        evidence=evidence,
    )

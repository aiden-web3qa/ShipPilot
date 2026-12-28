"""Create four independent exportable cases on a fresh persistent H06 test installation."""

import sqlite3
import time
from contextlib import closing, nullcontext
from datetime import timedelta

from core.common import now, utc
from edge.media.capture import tick
from edge.runtime import load
from lab.replay import read
from tests.identity_floor import RC, SHIP, get, issue, post, scan, status, wait_recording
from tests.storage_service import action, users
from tests.test_service import key, order


def _fresh_pair(env, sid):
    # A recording state alone does not mean an up-to-date pair is available.
    # Observe the recorder's own publication watermark, without locking its writer.
    start = tick()
    with closing(
        sqlite3.connect(env.edge.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None)
    ) as db:
        db.row_factory = sqlite3.Row
        while tick() - start < 5000:
            row, meta = load(db, sid)
            views = meta["views"]
            assert row["state"] == "RECORDING" and not meta["issues"] and not meta["gaps"], (
                row["state"],
                meta["issues"],
                meta["gaps"],
            )
            if {v["camera_id"] for v in views} == {"top", "side"} and all(
                v["writing"]
                and v["last_frame_ms"] is not None
                and v["last_frame_ms"] > start
                and 0 <= tick() - v["last_frame_ms"] < 60
                for v in views
            ):
                return
            time.sleep(0.01)
    raise AssertionError(("No fresh camera pair", sid, views))


def _record(env, client, site, ticket, tracking, seal, admin=None):
    client.headers["X-Station"] = site
    tid = issue(client)["shift_ticket_id"]
    sid = wait_recording(client, scan(client, tid, ticket, tracking)["session_id"])
    session = "/edge/v1/sessions/" + sid

    def physical(step, **values):
        post(client, f"/lab/device?station={site}&sid={sid}&action=" + step, values)

    def at_frame(kind, **fields):
        # Get epoch/revision first. The actual command still goes through the
        # complete cookie gateway, station policy, event log and recorder.
        body = dict(
            command_id=key(),
            shift_ticket_id=tid,
            action=kind,
            controller_epoch=status(client)["controller_epoch"],
            session_version=get(client, session)["session_version"],
            **fields,
        )
        _fresh_pair(env, sid)
        post(client, session + "/commands", body, 202)

    if admin is not None:
        assert action(admin, "backup", code=409)["code"] == "STATION_BUSY"
    if site == RC:
        _fresh_pair(env, sid)
        physical("outside", slot="R-29", hand_off_id="H-29")
    tare = dict(packaging_g=180, ice_g=0 if site == RC else 300, other_tare_g=0)
    physical("standard", **tare)
    if site == RC:
        physical("unpack")
    at_frame("SET_TARE", **tare, tare_record_id=key())
    if site == RC:
        physical("components", goods_g=2100)
    at_frame("SEAL", weight_version=2, seal_ref=seal)
    archive = "/lab/archive?station=" + site
    item = next(r for r in get(client, archive)["rows"] if r["ticket"] == ticket)
    eid = item["id"]
    post(client, "/lab/archive/" + eid + "?station=" + site, {})
    record = next(r for r in get(client, archive)["rows"] if r["id"] == eid)
    remote = record["remote"] or {}
    assert record["verified"]
    assert (
        not record["gaps"]
        and not record["issues"]
        and remote.get("completeness") == "COMPLETE"
        and not remote["missing_items"]
    ), (ticket, record["gaps"], record["issues"], remote.get("completeness"), remote.get("missing_items"))
    return eid


def _intake(receiver, eid, rid):
    view = get(receiver, "/floor/returns?eid=" + eid)
    lot = view["lots"][0]
    body = dict(
        local_ticket_id=lot["ticket"],
        evidence_id=eid,
        mapping_version=lot["mapping"],
        hand_off_id="H-29",
        storage_slot="R-29",
        received_at=utc(now()),
        case_version=view["version"],
    )
    path = "/v1/returns/" + rid
    ack = post(receiver, path + "/receipts", body, 201)
    inspect = dict(
        case_version=ack["case_version"],
        evidence_id=eid,
        intake_id=ack["intake_id"],
        weight_version=lot["weight"],
        input_version=1,
        asset_ids=lot["assets"],
        condition_notes=["外观正常"],
        observed_tracking="IN-9016",
        observed_seal=None,
        scope="FULL",
    )
    return post(receiver, path + "/inspections", inspect, 202)["case_version"]


def _correct(lead, peer, eid, target):
    change = dict(
        evidence_version=2,
        from_mapping_version=1,
        to_order_id=target["order_id"],
        to_package_id=target["packages"][0]["package_id"],
        to_return_id=None,
        reason="复核面单后纠正归属",
    )
    task = post(lead, "/v1/evidence/" + eid + "/binding-requests", change, 201)
    changed = post(
        peer,
        "/v1/binding-requests/" + task["binding_request_id"] + "/resolution",
        dict(request_version=1, expected_evidence_version=2, action="ACCEPT", reason="第二主管核实"),
    )
    assert changed["mapping_version"] == 2


def examples(env, crew=None):
    """Use the real cookie gateway, simulated station and signing/export workers."""
    from tests.continuity_flow import create

    xs = read("02")["exchanges"]
    jobs = {}
    with (
        users(env) if crew is None else nullcontext(crew) as (admin, _, service, sender),
        create(admin, "h6lead", "SUPERVISOR") as lead,
        create(admin, "h6peer", "SUPERVISOR") as peer,
        create(admin, "h6receiving", "RECEIVER") as receiver,
    ):

        def submit(item):
            assert post(service, "/v1/orders/events", item)["status"] == "APPLIED"

        def export(tag, rid, version, sources):
            request = dict(xs[19]["body"], return_id=rid, case_version=version, evidence_ids=sources)
            job = post(lead, "/v1/exports", request, 202)
            assert env.exports.once()
            final = get(lead, "/v1/exports/" + job["export_id"])
            assert final["status"] == "READY" and final["zip_sha256"], final
            jobs[tag] = final["export_id"]

        submit(xs[0]["body"])
        outgoing = _record(env, sender, SHIP, "CA-" + SHIP, "OUT-0081", "SEAL-01", admin)
        ret = dict(xs[7]["body"], deadline_at=utc(now() + timedelta(days=2)))
        post(service, "/v1/returns", ret, 201)
        incoming = _record(env, receiver, RC, "CA-" + RC, "IN-9016", "SEAL-H06")
        rid = ret["return_id"]
        export("normal", rid, _intake(receiver, incoming, rid), [outgoing, incoming])
        for tag in ("refund", "corrected", "history"):
            tracking = "OUT-" + tag.upper()
            item = order("-" + tag, tracking=tracking)
            submit(item)
            if tag == "history":
                tracking += "-V2"
                item = order("-" + tag, tracking=tracking)
                item.update(source_version=2, occurred_at="2026-11-30T11:00:00.000Z")
                submit(item)
            eid = _record(env, sender, SHIP, "SHIP-" + tag, tracking, "SEAL-" + tag)
            if tag == "corrected":
                item = order("-amended", tracking="OUT-AMENDED")
                submit(item)
                _correct(lead, peer, eid, item)
            rid = "R-" + tag
            post(
                service,
                "/v1/returns",
                dict(
                    ret,
                    event_id=key(),
                    return_id=rid,
                    external_return_no="EXT-" + rid,
                    kind="REFUND_ONLY",
                    expected_tracking=[],
                    order_id=item["order_id"],
                    lines=[
                        dict(package_line_id=item["packages"][0]["lines"][0]["package_line_id"], quantity=1)
                    ],
                ),
                201,
            )
            export(tag, rid, 1, [eid])
    return jobs

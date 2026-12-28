"""Lab controls for the real station client and the private loopback object store."""

import json

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from core.common import Problem
from edge.runtime import transaction
from edge.sync import sync
from edge.verify import verify
from lab.station import station_actor


def attach(env, check):
    @env.app.get("/lab/archive")
    def archive(request: Request, station: str | None = None):
        check(request)
        if station is not None and station not in env.supervisor.checks:
            raise HTTPException(404)
        actor = station_actor(env, request, station) if hasattr(env, "accounts") else None
        results = []
        with transaction(env.edge) as c:
            for row in c.execute(
                """select s.*,m.body,m.sha256,m.binding_json,m.sealed_utc,t.state as transfer_state,t.retry_after_utc,t.frozen,d.data,r.packet,r.objects
             from local_session s left join transfer t using(tenant,evidence_id)
             left join session_meta d using(tenant,session_id)
             left join sealed_manifest m using(tenant,evidence_id)
             left join trusted_receipt r using(tenant,evidence_id)
             where s.state in ('SEALED','QUARANTINED','ABORTED') and (? is null or s.station=?)
             order by coalesce(m.sealed_utc,'') desc""",
                (station, station),
            ):
                d = json.loads(row["data"] or "{}")
                m = json.loads(row["body"] or "{}")
                if actor and (
                    d.get("actor") != actor
                    or row["tenant"] != "DEMO"
                    or (m and (m.get("operator_id") != actor or m.get("station_id") != station))
                ):
                    continue
                b = json.loads(row["binding_json"] or "{}")
                rec = json.loads(row["packet"] or "null")
                valid = False
                if rec:
                    try:
                        valid = verify(rec, m, row["tenant"], json.loads(row["objects"]), env.keys)
                    except Problem:
                        valid = False
                results.append(
                    dict(
                        id=row["evidence_id"],
                        station=row["station"],
                        ticket=d.get("scan", {}).get("local_ticket_id"),
                        state=row["state"],
                        digest=row["sha256"],
                        sealed=row["sealed_utc"],
                        seal_ms=d.get("seal_ms"),
                        gaps=d.get("gaps", []),
                        issues=d.get("issues", []),
                        offline=row["station"] in env.supervisor.offline,
                        parts=[
                            dict(
                                seq=a["seq"],
                                view=a["view"],
                                role=a["role"],
                                size=a["bytes"],
                                source=a["source_asset_id"],
                                id=a["asset_id"],
                                sha=a["sha256"],
                            )
                            for a in m.get("assets", [])
                        ],
                        transfer=row["transfer_state"],
                        retry=row["retry_after_utc"],
                        frozen=bool(row["frozen"]),
                        binding=b,
                        receipt=rec["body"] if valid else None,
                        verified=valid,
                        weight=m.get("weight", {}).get("net_weight_g"),
                    )
                )
        for item in results:
            item["remote"] = None
            if item["offline"] or not item["digest"]:
                continue
            from core.evidence.register import can_see, record, status
            from core.uow import Context

            who = actor or ("picker" if item["station"] == "ST-03" else "receiver")
            try:
                with env.app.state.db.transaction("DEMO") as db:
                    r = record(db, item["id"])
                    can_see(db, Context("DEMO", who, "lab", item["station"]), r)
                    data = status(db, r)
                    item["remote"] = {
                        k: data[k]
                        for k in (
                            "version",
                            "binding",
                            "integrity",
                            "completeness",
                            "missing_items",
                            "time_proof",
                        )
                    }
            except Problem:
                pass
        recoveries = [r for r in env.supervisor.recovery if station is None or r.get("station") == station]
        if actor:
            visible = {r["id"] for r in results}
            recoveries = [r for r in recoveries if r.get("evidence_id") in visible]
        payload = dict(rows=results, disk=env.supervisor.storage(), recoveries=recoveries)
        if hasattr(env, "repo"):
            from pilot.switch_runtime import archive as versioned_archive

            board = env.repo.data["switching"]
            if board["isolated"] or board["journal"]:
                return payload
            try:
                return versioned_archive(board["active"], station, payload)
            except Problem as exc:
                return JSONResponse({"code": exc.code}, exc.status)
        return payload

    @env.app.post("/lab/archive/{eid}")
    def transfer(request: Request, eid: str, station: str | None = None):
        check(request)
        actor = station_actor(env, request, station) if hasattr(env, "accounts") else None
        with transaction(env.edge) as c:
            rec = c.execute(
                "select body,sha256 from sealed_manifest where evidence_id=?", (eid,)
            ).fetchone()
            if not rec:
                raise HTTPException(404)
            m = json.loads(rec[0])
            if actor and (
                m["operator_id"] != actor
                or not c.execute(
                    """select 1 from local_session join session_meta using(tenant,session_id)
                   where tenant='DEMO' and evidence_id=? and station=? and json_extract(data,'$.actor')=?""",
                    (eid, station, actor),
                ).fetchone()
            ):
                raise HTTPException(404)
        st = m["station_id"]
        if station is not None and station != st:
            raise HTTPException(404)
        if st in env.supervisor.offline:
            return JSONResponse({"code": "STATION_OFFLINE"}, 409)

        def headers(cmd=None):
            if st in env.supervisor.offline:
                raise httpx.ConnectError("offline")
            signed = env.headers(m["operator_id"], cmd, st)
            if actor:
                signed["X-Internal-Key"] = env.session
            return signed

        try:
            if hasattr(env, "repo"):
                from pilot.switch_runtime import check_transfer

                check_transfer(
                    env.repo.data["switching"]["active"],
                    st,
                    m,
                    raw=rec[0],
                    checksum=rec[1],
                    evidence_id=eid,
                )
            with httpx.Client(base_url=env.storage.origin, timeout=40, trust_env=False) as h:
                if st == "RC-02":
                    from edge.intake import flush

                    with transaction(env.edge) as c:
                        held = c.execute(
                            "select 1 from custody_outbox where ticket=?", (m["local_ticket_id"],)
                        ).fetchone()

                    def send(path, body, idem):
                        reply = h.post("/v1/" + path, headers=headers(idem), json=body)
                        if not reply.is_success:
                            raise Problem(reply.status_code, reply.json()["code"])
                        return reply.json()

                    if held:
                        flush(env.edge, m["local_ticket_id"], send, custody_only=True)
                res = sync(env.edge, env.boot, eid, h, headers, env.keys, env.worker.once)
                if st == "RC-02" and held:
                    flush(env.edge, m["local_ticket_id"], send)
                return dict(state=res["integrity"])
        except Problem as e:
            return JSONResponse({"code": e.code}, e.status)
        except (OSError, httpx.TransportError):
            return JSONResponse({"code": "RETRY_TRANSFER"}, 503)

"""Lab-only controls are outside the station command API."""

import json
from uuid import uuid4

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from core.common import Problem, now, utc
from core.weight import check as verify
from edge.commands import session
from edge.runtime import load, transaction
from edge.scale.service import confirm_empty, payload


def station_actor(env, request, station):
    site = {"ST-03": ("picker", "shipping"), "RC-02": ("receiver", "returns")}
    if station not in site:
        raise HTTPException(404, "UNKNOWN_STATION")
    legacy, right = site[station]
    if not hasattr(env, "accounts"):
        return legacy
    identity = getattr(request.state, "principal", None)
    if not identity or right not in identity["permissions"]:
        raise HTTPException(403, "STATION_DENIED")
    return identity["username"]


def attach_station(env, check):
    app = env.app
    sv = env.supervisor

    @app.get("/lab/device")
    def device(request: Request, station: str):
        check(request)
        if station not in sv.checks:
            raise HTTPException(404)
        gate = env.local.gates.get(("DEMO", station))
        actor = station_actor(env, request, station)
        secure = hasattr(env, "accounts")
        if secure and gate and gate.body and gate.body["actor_id"] != actor:
            gate = None
        result = dict(
            diagnostics=sv.checks[station],
            ticket=gate.body["shift_ticket_id"] if gate and gate.body and not gate.revoked else None,
            local={"X-Station": station} if secure else env.local_headers(station),
            station_auth={"X-Station": station}
            if secure
            else (None if station in sv.offline else env.headers(actor, None, station)),
            active=None,
            offline=station in sv.offline,
            preview={},
            weights=[],
            pending=[],
        )
        if secure and station == "RC-02":
            from pilot.identity_policy import members

            result["supervisor_ready"] = bool(members(env, {"manage", "approve"}))
        sid = None
        with transaction(env.edge) as c:
            if env.pilot:
                from pilot.gate import station_status

                result["admission"] = station_status(c, station, actor, env)
            pending = c.execute(
                """select scan_id,payload from scan_inbox where station=? and state='WAITING' order by seq""",
                (station,),
            )
            for r in pending:
                info = json.loads(r[1])
                if not secure or info.get("_actor") == actor:
                    result["pending"].append(dict(id=r[0], ticket=info["local_ticket_id"]))
            row = c.execute(
                """select session_id from local_session where station=? and state in ('STARTING','RECORDING','CLOSING')""",
                (station,),
            ).fetchone()
            if row:
                sid = row[0]
                record, d = load(c, sid)
                if secure and d["actor"] != actor:
                    result["busy"] = True
                    return result
                result.update(
                    started=d.get("recorded_at"),
                    active_ticket=d["scan"]["local_ticket_id"],
                    tail=(d["scan"].get("scan_value") or "")[-4:],
                    outside=d.get("outside"),
                    opened=d.get("opened"),
                    checked_parts=d.get("checked_parts"),
                    preview=sv.previews.get(sid, {}),
                    measured={
                        k: None if v["mg"] is None else v["mg"] / 1000
                        for k, v in (d["fields"] if d.get("ref") else d.get("sources", {})).items()
                    },
                    matched=d.get("lookup"),
                    delay=d.get("delay_ms"),
                    locked=d.get("locked_at"),
                    clips=d.get("clips", []),
                    weights=[
                        dict(
                            v=r["weight_version"],
                            net=r["net_mg"],
                            ref=r["tare_ref"],
                            old=r["invalidated_seq"] is not None,
                        )
                        for r in c.execute(
                            "select * from local_weight where session_id=? order by weight_version desc",
                            (sid,),
                        )
                    ],
                )
                if d.get("weight"):
                    result.update(verified=verify(payload(c, record, d)), sources=d["fields"])
        if sid:
            result["active"] = session(env.edge, station, sid, actor)
        return result

    @app.post("/lab/device")
    def control(
        request: Request, station: str, action: str, sid: str = "", measurements: dict | None = None
    ):
        check(request)
        if station not in sv.checks:
            raise HTTPException(404)
        actor = station_actor(env, request, station)
        secure = hasattr(env, "accounts")
        try:
            if action == "report":
                ident = str(uuid4())
                with transaction(env.edge) as c:
                    c.execute(
                        "insert into incident values(?,?,?,?,?)",
                        (
                            ident,
                            station,
                            actor if secure else "lab",
                            utc(now()),
                            json.dumps(sv.problems(station)),
                        ),
                    )
                return dict(id=ident)
            if action in ("check", "disk", "main", "ambiguous", "scale", "gun", "side", "swap"):
                return sv.check(station, None if action == "check" else action)
            if action in ("offline", "online"):
                with env.local.lock, transaction(env.edge) as c:
                    if (
                        secure
                        and c.execute(
                            """select 1 from local_session join session_meta using(tenant,session_id)
                           where station=? and state in ('STARTING','RECORDING','CLOSING')
                           and json_extract(data,'$.actor') != ?""",
                            (station, actor),
                        ).fetchone()
                    ):
                        raise HTTPException(409, "STATION_BUSY")
                    if action == "offline":
                        sv.offline.add(station)
                    else:
                        sv.offline.discard(station)
            else:
                with transaction(env.edge) as c:
                    record, d = load(c, sid)
                    if record["station"] != station or (secure and d["actor"] != actor):
                        raise HTTPException(404)
                    if action in ("outside", "unpack", "components"):
                        from edge.intake import mark

                        return mark(c, record, d, action, measurements or {})
                    if action == "confirm_empty":
                        ref = str(uuid4())
                        confirm_empty(c, record, d, measurements or {}, ref)
                        return {"tare_record_id": ref}
                sv.replay(sid, action, measurements if action == "standard" and measurements else None)
            return {"ok": True}
        except Problem as e:
            return JSONResponse({"code": e.code}, e.status)

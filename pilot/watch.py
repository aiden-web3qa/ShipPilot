"""First-shift rehearsal. Hold only the affected station in the scan transaction."""

import json
import shutil
from datetime import datetime
from uuid import uuid4

from core.common import Problem, digest, now, require, utc
from edge.runtime import transaction
from edge.verify import verify as verify_receipt
from pilot import gate, outage, shift_device

CREW = {"lead": "both", "both": "lead"}
ACTIONS = {
    "CAMERA": "保留在途材料，隔离主路停写区间。检查备用台，再试录前后两单并回放。",
    "BINDING": "先隔离实物与争议材料。复核两单边界、绑定版本和封存摘要，原件不得覆盖。",
    "BACKLOG": "核对网络、封存空间与最老待传。逐单验签，再用模拟负载复测跨班补传。",
}
DEVICE = {
    "NORMAL": "正常复测",
    "MAIN_STOP": "主路停写",
    "FOREIGN_FRAME": "首帧串单",
    "MISBIND": "两单材料互换",
    "STALE_BINDING": "旧绑定版本",
    "SCALE_DRIFT": "锁重漂移",
    "SCAN_SPLIT": "扫码中断",
    "FILE_CHANGED": "封存后文件变动",
}
CAPACITY = {
    "NORMAL": "正常复测",
    "SLOW_UPLINK": "上行不足",
    "LOW_DISK": "空间不足",
    "WRONG_RECEIPT": "回执错绑",
    "NO_RENEWAL": "许可到期",
    "UNDERSTAFFED": "人力不足",
}
TTL_MS = 300000


def origin(station):
    return dict(
        station=station,
        revision=0,
        owner="lead",
        incident=None,
        handover=None,
        simulated=True,
        production_open=False,
        field_signed=False,
    )


def install(env):
    with transaction(env.edge) as c:
        c.execute(
            "create table if not exists shift_watch(station text primary key, body text not null, head text)"
        )
        c.execute("""create table if not exists shift_history(station text, revision integer, body text not null,
                     primary key(station,revision))""")
        c.execute("""create table if not exists shift_command(actor text, idem text, fp text not null,
                     response text not null, primary key(actor,idem))""")
        for station in gate.OWNERS:
            c.execute(
                "insert into shift_watch values(?,?,null) on conflict(station) do nothing",
                (station, gate.encode(origin(station))),
            )
    env.supervisor.shift_guard = guard


def validate(st, events):
    prev = None
    for i, e in enumerate(events, 1):
        require(
            e["revision"] == i and e["previous"] == prev and e["station"] == st["station"],
            409,
            "SHIFT_CHAIN",
        )
        prev = digest(e)
    require(
        len(events) == st["revision"]
        and (events[-1]["state"] == digest(st) if events else st == origin(st["station"])),
        409,
        "SHIFT_CHANGED",
    )


def load(c, station):
    require(isinstance(station, str) and station in gate.OWNERS, 422, "STATION")
    row = c.execute("select body,head from shift_watch where station=?", (station,)).fetchone()
    require(row, 409, "SHIFT_CHANGED")
    st = json.loads(row[0])
    events = [
        json.loads(r[0])
        for r in c.execute("select body from shift_history where station=? order by revision", (station,))
    ]
    require(st["station"] == station, 409, "SHIFT_CHANGED")
    validate(st, events)
    require(row[1] == (digest(events[-1]) if events else None), 409, "SHIFT_CHAIN")
    return st, events


def blocked(st):
    return bool(st["incident"] or st["handover"])


def guard(c, station):
    st, _ = load(c, station)
    require(not blocked(st), 409, "SHIFT_BUSY")


def record(c, st, events, actor, action, info):
    st["revision"] += 1
    event = dict(
        revision=st["revision"],
        station=st["station"],
        actor=actor,
        action=action,
        at=utc(now()),
        info=info,
        previous=digest(events[-1]) if events else None,
        state=digest(st),
    )
    c.execute(
        "insert into shift_history values(?,?,?)", (st["station"], st["revision"], gate.encode(event))
    )
    c.execute(
        "update shift_watch set body=?,head=? where station=?",
        (gate.encode(st), digest(event), st["station"]),
    )
    events.append(event)


def snapshot(env, c, station):
    rows = c.execute(
        """select l.session_id, l.evidence_id, l.state as local_state, m.sha256,
        m.body, m.sealed_utc, t.state,t.manifest_sha256,r.packet,r.objects
        from local_session l left join sealed_manifest m using(tenant,evidence_id)
        left join transfer t using(tenant,evidence_id)
        left join trusted_receipt r using(tenant,evidence_id)
        where l.tenant='DEMO' and l.station=? order by l.session_id""",
        (station,),
    ).fetchall()
    pending = verified = active = oldest = 0
    discrepancies = []
    detail = []
    for r in rows:
        status = r["local_state"]
        if status in ("STARTING", "RECORDING", "CLOSING"):
            active += 1
        elif status == "SEALED" or r["sha256"]:
            good = False
            if r["state"] == "VERIFIED" and r["packet"]:
                try:
                    m = json.loads(r["body"])
                    good = (
                        r["evidence_id"] == m["evidence_id"]
                        and m["station_id"] == station
                        and digest(m) == r["sha256"] == r["manifest_sha256"]
                        and verify_receipt(
                            json.loads(r["packet"]), m, "DEMO", json.loads(r["objects"]), env.keys
                        )
                    )
                except (Problem, ValueError, KeyError, TypeError, AttributeError, OverflowError):
                    good = False
            if good:
                verified += 1
            else:
                pending += 1
                if r["sealed_utc"]:
                    oldest = max(
                        oldest, int((now() - datetime.fromisoformat(r["sealed_utc"])).total_seconds())
                    )
                if r["state"] in ("VERIFIED", "QUARANTINED") or not r["state"]:
                    discrepancies.append(r["evidence_id"])
        elif status == "QUARANTINED" and r["evidence_id"] not in getattr(env.local, "isolated", set()):
            discrepancies.append(r["evidence_id"])
        detail.append([r["session_id"], r["evidence_id"], status, r["sha256"], r["state"]])
    waiting = c.execute(
        "select count(*) from scan_inbox where station=? and state='WAITING'", (station,)
    ).fetchone()[0]
    problems = list(env.supervisor.problems(station))
    if discrepancies:
        problems.append("CHECK_RECEIPTS")
    if station in env.supervisor.offline:
        problems.append("OFFLINE")
    return dict(
        active=active,
        waiting=waiting,
        pending=pending,
        verified=verified,
        sealed=verified + pending,
        oldest_s=oldest,
        free_mb=shutil.disk_usage(env.root).free // 1000000,
        problems=problems,
        discrepancies=discrepancies,
        ledger_sha256=digest(detail),
        pilot_mode=gate.read(c, station)["mode"],
        shop_paused=env.pilot_paused,
    )


def remaining(incident):
    left = (incident.get("until") or 0) - gate.ticks()
    return (left + 999) // 1000 if 0 < left <= TTL_MS else 0


def view(env, c, st, events):
    incident = st["incident"]
    active = incident and incident["kind"] == "BACKLOG"
    return dict(
        st,
        incident=dict(incident, remaining_s=remaining(incident)) if incident else None,
        recent=events[-12:][::-1],
        scenarios=CAPACITY if active else DEVICE,
        fallback="BACKUP-OUT" if st["station"] == "ST-03" else "BACKUP-IN",
        blocked=blocked(st),
        snapshot=snapshot(env, c, st["station"]),
    )


def run(station, kind, scenario):
    if kind == "BACKLOG":
        result = outage.run(station, scenario)
    else:
        result = shift_device.check(station, scenario)
    require(
        result["station"] == station and result["scenario"] == scenario and result["simulated"] is True,
        409,
        "RECHECK_REQUIRED",
    )
    return result


def stop_batch(c, station, actor):
    st = gate.read(c, station)
    if st["mode"] not in ("TRAINING", "STOPPED"):
        st.update(mode="STOPPED", expires_ms=None)
        gate.record(c, st, actor, "STOP", dict(reason="SHIFT_BUSY", batch=st["batch"]))


def clear_check(incident):
    incident.update(check=None, scenario=None, until=None, context=None)


def context(env, c, station):
    site = gate.read(c, station)
    return digest([env.boot, env.local.config_hash, site["revision"], env.supervisor.generations[station]])


def transition(env, c, st, events, b, actor, result):
    station = st["station"]
    op = b["action"]
    hand = st["handover"]
    inc = st["incident"]
    owner = actor == st["owner"]
    snap = snapshot(env, c, station)
    info = {"snapshot": snap}
    require(not hand or op in ("ACCEPT", "CANCEL", "ALERT"), 409, "SHIFT_PENDING")
    if op in ("ALERT", "HANDOVER") and getattr(env, "rig_enabled", False):
        from pilot import rig

        rig.stop(c, station, actor, "SHIFT_BUSY")
    if op == "ALERT":
        kind = b["kind"]
        require(kind in ACTIONS, 422, "KIND")
        require(not inc or inc["kind"] == kind, 409, "ANOTHER_INCIDENT")
        if not inc:
            inc = st["incident"] = dict(
                id=str(uuid4()),
                at=utc(now()),
                by=actor,
                kind=kind,
                times=0,
                claimed=None,
                action=ACTIONS[kind],
                affected=b.get("affected")
                or [
                    r[0]
                    for r in c.execute(
                        """select evidence_id from local_session where station=? and state not in ('ABORTED')
                order by rowid desc limit 2""",
                        (station,),
                    )
                ],
            )
        inc["times"] += 1
        clear_check(inc)
        stop_batch(c, station, actor)
        info.update(kind=kind, incident=inc["id"], affected=inc["affected"])
    elif op == "HANDOVER":
        require(owner, 403, "SHIFT_OWNER")
        require(not snap["active"], 409, "WAIT_SEAL")
        stop_batch(c, station, actor)
        if hasattr(env, "accounts"):
            from pilot.identity_policy import members

            others = [name for name in members(env, {"manage"}) if name != actor]
            require(others, 409, "NO_RELIEF")
            recipient = b.get("recipient", others[0])
            require(recipient in others, 409, "NO_RELIEF")
        else:
            recipient = CREW[actor]
        st["handover"] = {"from": actor, "to": recipient, "at": utc(now())}
        if inc:
            clear_check(inc)
        info.update(st["handover"])
    elif op in ("ACCEPT", "CANCEL"):
        require(hand, 409, "SHIFT_PENDING")
        require(actor == hand["to"] if op == "ACCEPT" else owner, 403, "SHIFT_OWNER")
        if op == "ACCEPT":
            st["owner"] = actor
            if inc:
                inc["claimed"] = None
                clear_check(inc)
        st["handover"] = None
        info.update(hand)
    else:
        require(inc, 409, "SHIFT_CLAIM")
        info.update(incident=inc["id"], kind=inc["kind"])
        if op == "CLAIM":
            require(owner, 403, "SHIFT_OWNER")
            require(not inc["claimed"], 409, "SHIFT_CLAIM")
            inc["claimed"] = actor
        elif op == "CHECK":
            require(actor == inc["claimed"], 403, "SHIFT_CLAIM")
            require(not snap["active"], 409, "WAIT_SEAL")
            choices = CAPACITY if inc["kind"] == "BACKLOG" else DEVICE
            require(b["scenario"] in choices, 422, "BAD_SCENARIO")
            info.update(scenario=b["scenario"])
            if result is None:
                clear_check(inc)
                inc["context"] = context(env, c, station)
                record(c, st, events, actor, "CHECK_BEGIN", info)
                return inc["kind"]
            require(inc["context"] == context(env, c, station), 409, "SHIFT_CHANGED")
            inc.update(
                check=result,
                scenario=b["scenario"],
                until=gate.ticks() + TTL_MS if result["passed"] else None,
            )
            info.update(result=result, sha256=digest(result))
        elif op == "RESUME":
            require(inc["claimed"] and actor != inc["claimed"], 403, "INDEPENDENT_APPROVAL")
            require(not snap["active"], 409, "WAIT_SEAL")
            require(
                inc["check"] and inc["check"]["passed"] is True and inc["scenario"] == "NORMAL",
                409,
                "RECHECK_REQUIRED",
            )
            require(remaining(inc), 409, "RECHECK_EXPIRED")
            require(inc["context"] == context(env, c, station), 409, "SHIFT_CHANGED")
            require(not snap["pending"] and not snap["problems"], 409, "RECONCILE_FIRST")
            if inc["kind"] == "BACKLOG":
                from pilot import endurance

                endurance.guard_resume(env, c, station)
            info.update(checked_by=inc["claimed"], proof=digest(inc["check"]))
            st["incident"] = None
        else:
            raise Problem(422, "ACTION")
    record(c, st, events, actor, op, info)
    return None

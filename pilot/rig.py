"""Optional first-shift equipment interlock. Only the local simulated lab can install it."""

import json
from uuid import uuid4

from core.common import Problem, digest, now, require, utc
from edge.devices.control import CONFIG
from edge.runtime import transaction
from pilot import gate, watch

TTL_MS = 900_000
CHANNELS = (2, 3, 4)
SCENARIOS = {
    "io": {
        "NORMAL": "正常复测",
        "PORT_SWAP": "端口互换",
        "WRONG_DEVICE": "设备不匹配",
        "SCAN_SPLIT": "扫码分段",
        "SCAN_DISCONNECT": "扫码枪断线",
        "SCALE_DRIFT": "秤值漂移",
        "SCALE_DISCONNECT": "电子秤断开",
        "OVERLOAD": "超量程",
        "BAD_CRC": "报文校验错误",
        "RETRY": "断线后完整重试",
        "ZERO_DRIFT": "零点漂移",
        "STUCK_READING": "读数异常停滞",
        "SCAN_STICKY": "连续扫码粘包",
    },
    "video": {
        "NORMAL": "正常复测",
        "FRAME_GAP": "录像缺帧",
        "FOREIGN_FRAME": "混入邻单",
        "CLOCK_SKEW": "时钟偏移",
    },
}


def origin(station):
    return dict(
        station=station,
        revision=0,
        mode="IDLE",
        channels=2,
        batch=None,
        profile=None,
        started=None,
        io=None,
        video=None,
        requester=None,
        approver=None,
        simulated=True,
        production_open=False,
        field_signed=False,
    )


def install(env):
    with transaction(env.edge) as c:
        c.execute(
            "create table if not exists rig_state(station text primary key, body text not null, head text)"
        )
        c.execute("""create table if not exists rig_event(station text,revision integer,body text not null,
            primary key(station,revision))""")
        c.execute("""create table if not exists rig_result(station text,revision integer,body text not null,
            primary key(station,revision),foreign key(station,revision) references rig_event)""")
        c.execute("""create table if not exists rig_request(actor text, idem text, fp text not null, response text not null,
            primary key(actor,idem))""")
        for station in gate.OWNERS:
            c.execute(
                "insert into rig_state values(?,?,null) on conflict(station) do nothing",
                (station, gate.encode(origin(station))),
            )

    # The same admission callback is used for idle starts, busy queues, waiting
    # confirmations and pilot approvals. None of these may bypass an active rig hold.
    def guard(c, station):
        watch.guard(c, station)
        require(not restricted(env, c, station), 409, "RIG_BUSY")

    env.supervisor.shift_guard = guard
    env.rig_enabled = True


def profile(env, station, channels):
    return dict(
        boot=env.boot,
        config=env.local.config_hash,
        epoch=env.supervisor.generations[station],
        mapping=digest(CONFIG["stations"][station]),
        protocol=digest([CONFIG["serial"], CONFIG["scanner"]]),
        channels=channels,
    )


def event_check(st, events, head):
    previous = None
    for i, item in enumerate(events, 1):
        require(
            item["revision"] == i and item["station"] == st["station"] and item["previous"] == previous,
            409,
            "RIG_CHAIN",
        )
        previous = digest(item)
    require(previous == head, 409, "RIG_CHAIN")
    require(
        len(events) == st["revision"]
        and (events[-1]["state"] == digest(st) if events else st == origin(st["station"])),
        409,
        "RIG_CHANGED",
    )


def load(c, station):
    require(isinstance(station, str) and station in gate.OWNERS, 422, "STATION")
    row = c.execute("select body,head from rig_state where station=?", (station,)).fetchone()
    require(row, 409, "RIG_CHANGED")
    try:
        st = json.loads(row[0])
        records = [
            json.loads(r[0])
            for r in c.execute("select body from rig_event where station=? order by revision", (station,))
        ]
        require(st["station"] == station, 409, "RIG_CHANGED")
        event_check(st, records, row[1])
        return st, records
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise Problem(409, "RIG_CHANGED") from exc


def check_result(result, station, info):
    group = info["group"]
    require(
        result["station"] == station
        and result["simulated"] is True
        and type(result["passed"]) is bool
        and result["scenario"] == info["scenario"]
        and result["passed"] == info["passed"]
        and (group == "io" or (group == "video" and result["channels"] == info["channels"]))
        and digest(result) == info["sha256"],
        409,
        "RIG_PROOF",
    )


def proof(c, station, ref):
    if ref is None:
        return None
    row = c.execute(
        "select body from rig_result where station=? and revision=?", (station, ref["revision"])
    ).fetchone()
    require(row, 409, "RIG_PROOF")
    try:
        data = json.loads(row[0])
        check_result(data, station, ref)
        return data
    except (KeyError, ValueError, TypeError) as exc:
        raise Problem(409, "RIG_PROOF") from exc


def ready(st):
    return all(
        st[k]
        and st[k]["group"] == k
        and st[k]["passed"] is True
        and st[k]["scenario"] == "NORMAL"
        and st[k]["batch"] == st["batch"]
        and st[k]["channels"] == st["channels"]
        for k in SCENARIOS
    )


def status(env, st):
    mode = st["mode"]
    if mode in ("IDLE", "STOPPED"):
        return mode, 0
    if st["profile"] != profile(env, st["station"], st["channels"]):
        return "CHANGED", 0
    left = st["started"] + TTL_MS - gate.ticks()
    if not 0 < left <= TTL_MS:
        return "EXPIRED", 0
    return mode, (left + 999) // 1000


def restricted(env, c, station):
    st, _ = load(c, station)
    mode, _ = status(env, st)
    if mode == "IDLE":
        return False
    if mode != "APPROVED" or not ready(st) or st["requester"] == st["approver"]:
        return True
    for key in SCENARIOS:
        proof(c, station, st[key])
    return False


def active(c, station):
    return (
        c.execute(
            """select 1 from local_session where station=? and
        state in ('STARTING','RECORDING','CLOSING')""",
            (station,),
        ).fetchone()
        is not None
    )


def view(env, c, st, events):
    mode, remaining = status(env, st)
    station = st["station"]
    signals = watch.blocked(watch.load(c, station)[0])
    return dict(
        st,
        mode=mode,
        remaining_s=remaining,
        blocked=mode not in ("APPROVED", "IDLE"),
        eligible=mode == "CHECKING" and ready(st) and not signals and not env.pilot_paused,
        active=active(c, station),
        shop_paused=env.pilot_paused,
        shift_blocked=signals,
        scenarios=SCENARIOS,
        recent=events[-12:][::-1],
        io=proof(c, station, st["io"]),
        video=proof(c, station, st["video"]),
    )


def record(c, st, events, actor, op, info, result=None):
    station = st["station"]
    st["revision"] += 1
    event = dict(
        station=station,
        revision=st["revision"],
        at=utc(now()),
        actor=actor,
        action=op,
        batch=st["batch"],
        info=info,
        previous=digest(events[-1]) if events else None,
        state=digest(st),
    )
    c.execute("insert into rig_event values(?,?,?)", (station, st["revision"], gate.encode(event)))
    if result is not None:
        c.execute("insert into rig_result values(?,?,?)", (station, st["revision"], gate.encode(result)))
    c.execute(
        "update rig_state set body=?,head=? where station=?", (gate.encode(st), digest(event), station)
    )
    events.append(event)


def stop(c, station, actor, reason):
    st, events = load(c, station)
    if st["mode"] not in ("IDLE", "STOPPED"):
        st["mode"] = "STOPPED"
        record(c, st, events, actor, "STOP", dict(reason=reason))


def transition(env, c, st, events, b, actor, result=None):
    op = b["action"]
    site = st["station"]
    mode, _ = status(env, st)
    info = {}
    if op == "STOP":
        require(st["batch"] and b["batch"] == st["batch"], 409, "STALE_REVISION")
        require(st["mode"] != "STOPPED", 409, "MODE")
        st["mode"] = "STOPPED"
        watch.stop_batch(c, site, actor)
        info = {"reason": "SUPERVISOR"}
    else:
        watch.guard(c, site)
        require(not active(c, site), 409, "WAIT_SEAL")
        if op == "ARM":
            require(mode in ("IDLE", "STOPPED", "EXPIRED", "CHANGED"), 409, "STOP_FIRST")
            watch.stop_batch(c, site, actor)
            st.update(
                origin(site)
                | dict(
                    revision=st["revision"],
                    mode="CHECKING",
                    started=gate.ticks(),
                    batch=str(uuid4()),
                    channels=b["channels"],
                    profile=profile(env, site, b["channels"]),
                )
            )
            info = dict(channels=st["channels"], profile=st["profile"])
        elif op == "CHECK":
            require(mode == "CHECKING", 409, "MODE")
            group = b["group"]
            info = dict(group=group, scenario=b["scenario"], channels=st["channels"], batch=st["batch"])
            if result is None:
                st[group] = None
                record(c, st, events, actor, "CHECK_BEGIN", info)
                return (site, st["channels"], group, b["scenario"])
            require(
                events[-1]["action"] == "CHECK_BEGIN"
                and events[-1]["info"] == info
                and events[-1]["actor"] == actor,
                409,
                "STALE_REVISION",
            )
            info.update(revision=st["revision"] + 1, sha256=digest(result), passed=result["passed"])
            check_result(result, site, info)
            st[group] = info
        elif op in ("REQUEST", "APPROVE"):
            require(mode == ("CHECKING" if op == "REQUEST" else "PENDING"), 409, "MODE")
            require(ready(st) and not env.supervisor.problems(site), 409, "NOT_READY")
            for group in SCENARIOS:
                proof(c, site, st[group])
            info = {k: st[k]["sha256"] for k in SCENARIOS}
            if op == "REQUEST":
                st.update(mode="PENDING", requester=actor)
            else:
                require(actor != st["requester"], 403, "INDEPENDENT_APPROVAL")
                st.update(mode="APPROVED", approver=actor)
        else:
            raise Problem(422, "ACTION")
    record(c, st, events, actor, op, info, result)
    return None


def export(env, c, station):
    st, events = load(c, station)
    results = {str(e["revision"]): proof(c, station, e["info"]) for e in events if e["action"] == "CHECK"}
    mode, left = status(env, st)
    return dict(
        format="equipment-rehearsal/1",
        at=utc(now()),
        state=st,
        events=events,
        results=results,
        head=digest(events[-1]) if events else None,
        scope=gate.SCOPE,
        simulated=True,
        production_open=False,
        field_signed=False,
        effective_mode=mode,
        remaining_s=left,
    )


def validate_export(doc):
    st = doc["state"]
    require(
        tuple(doc["scope"]) == gate.SCOPE
        and st["station"] in gate.OWNERS
        and all(
            item["simulated"] is True and item["production_open"] is False and item["field_signed"] is False
            for item in (doc, st)
        ),
        409,
        "SCOPE",
    )
    events = doc["events"]
    event_check(st, events, doc["head"])
    refs = {}
    for event in events:
        if event["action"] == "CHECK":
            info = event["info"]
            k = str(event["revision"])
            require(
                info["revision"] == event["revision"] and info["batch"] == event["batch"], 409, "RIG_PROOF"
            )
            check_result(doc["results"][k], st["station"], info)
            refs[k] = info
    require(set(refs) == set(doc["results"]), 409, "RIG_PROOF")
    for group in SCENARIOS:
        ref = st[group]
        if ref:
            require(refs[str(ref["revision"])] == ref and ref["group"] == group, 409, "RIG_PROOF")
    if st["mode"] == "APPROVED":
        require(
            ready(st)
            and st["requester"] != st["approver"]
            and st["requester"] in watch.CREW
            and st["approver"] in watch.CREW,
            409,
            "INDEPENDENT_APPROVAL",
        )

"""Pilot-only admission ledger. Serialized by the same SQLite transaction as scan creation."""

import json
import time
from uuid import uuid4

from core.common import Problem, digest, now, require, utc
from edge.runtime import transaction
from pilot import desk, devices, outage

NAMES = {
    "H01": "机位与试录",
    "H02": "扫码与参考件",
    "H03": "跨班断网与补传",
    "H04": "五秒读图与遮罩",
    "H05": "审批与回执",
    "H06": "隔离恢复与首单",
    "H07": "升级与回退",
    "H08": "首班与人工容量",
    "H09": "多服务故障",
}
OWNERS = {"ST-03": "picker", "RC-02": "receiver"}
ARCHIVE = ("H06", "H07", "H09")
SCOPE = ("DEMO", "SHOP-A", "WH1")


def encode(d):
    return json.dumps(d, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def baseline(env, station):
    return dict(
        station=station,
        mode="TRAINING",
        revision=0,
        limit=0,
        used=0,
        operator=OWNERS[station],
        fallback="BACKUP-OUT" if station == "ST-03" else "BACKUP-IN",
        checks={},
        results={},
        requester=None,
        approver=None,
        batch=None,
        config=env.config_hash,
        boot=env.boot,
        simulated=True,
        production_open=False,
        field_signed=False,
        course="LOCAL",
        expires_ms=None,
    )


def install(env):
    with transaction(env.edge) as c:
        c.execute(
            "create table if not exists pilot_state(station text primary key, body text not null, head text)"
        )
        c.execute(
            "create table if not exists pilot_event(station text,revision integer,body text not null,primary key(station,revision))"
        )
        c.execute(
            "create table if not exists pilot_replay(actor text,idem text,fp text not null,response text not null,primary key(actor,idem))"
        )
        c.execute(
            "create table if not exists pilot_reader(station text,participant integer,actor text,token text unique,started integer,answer text,primary key(station,participant))"
        )
        for station in OWNERS:
            c.execute(
                "insert into pilot_state values(?,?,null) on conflict(station) do nothing",
                (station, encode(baseline(env, station))),
            )
    env.supervisor.pilot_admission = lambda c, s, a, sid: admit(c, s, a, sid, env)


def ticks():
    return time.monotonic_ns() // 1_000_000


def read(c, station):
    require(isinstance(station, str) and station in OWNERS, 422, "STATION")
    row = c.execute("select body,head from pilot_state where station=?", (station,)).fetchone()
    require(row, 409, "PILOT_STATE")
    st = json.loads(row[0])
    head = c.execute(
        "select body from pilot_event where station=? order by revision desc limit 1", (station,)
    ).fetchone()
    require(
        st["station"] == station
        and row[1] == (digest(json.loads(head[0])) if head else None)
        and (
            json.loads(head[0])["state"] == digest(st)
            if head
            else st["revision"] == 0 and st["mode"] == "TRAINING"
        ),
        409,
        "PILOT_CHANGED",
    )
    return st


def journal(c, st):
    rows: list[dict] = []
    link = None
    for rec in c.execute(
        "select body from pilot_event where station=? order by revision", (st["station"],)
    ):
        event = json.loads(rec[0])
        require(
            event["station"] == st["station"]
            and event["previous"] == link
            and event["revision"] == len(rows) + 1,
            409,
            "PILOT_CHAIN",
        )
        link = digest(event)
        rows.append(event)
    require(len(rows) == st["revision"], 409, "PILOT_CHAIN")
    return rows


def record(c, st, actor, action, info=None):
    prior = journal(c, st)
    st["revision"] += 1
    event = dict(
        station=st["station"],
        revision=st["revision"],
        actor=actor,
        at=utc(now()),
        action=action,
        info=info,
        state=digest(st),
        previous=digest(prior[-1]) if prior else None,
    )
    c.execute("insert into pilot_event values(?,?,?)", (st["station"], st["revision"], encode(event)))
    c.execute(
        "update pilot_state set body=?,head=? where station=?", (encode(st), digest(event), st["station"])
    )


def time_left(st):
    left = st["expires_ms"] - ticks() if st["expires_ms"] else 0
    return left if 0 < left <= 900000 else 0


def refusal(st, actor, env):
    if getattr(env, "pilot_paused", False):
        return "PILOT_CLOSED"
    if st["mode"] == "TRAINING":
        return None
    if st["mode"] != "LIMITED" or st["used"] >= st["limit"]:
        return "PILOT_CLOSED"
    if st["operator"] != actor or env.boot != st["boot"] or env.local.config_hash != st["config"]:
        return "PILOT_SCOPE"
    if not time_left(st):
        return "PILOT_EXPIRED"
    return None


def station_status(c, station, actor, env):
    from pilot import rig, watch

    st = read(c, station)
    if getattr(env.supervisor, "shift_guard", None) and watch.blocked(watch.load(c, station)[0]):
        return dict(mode="SHIFT", allowed=False, remaining=0)
    if getattr(env, "rig_enabled", False) and rig.restricted(env, c, station):
        return dict(mode="RIG", allowed=False, remaining=0)
    reason = refusal(st, actor, env)
    mode = "STOPPED" if getattr(env, "pilot_paused", False) else st["mode"]
    return dict(
        mode={"PILOT_EXPIRED": "EXPIRED", "PILOT_SCOPE": "CHANGED"}.get(reason or "", mode),
        allowed=reason is None,
        remaining=max(0, st["limit"] - st["used"]),
    )


def view(c, st):
    answers = [
        json.loads(row[0])
        for row in c.execute(
            "select answer from pilot_reader where station=? and answer is not null order by participant",
            (st["station"],),
        )
    ]
    blockers = [code for code in NAMES if not st["checks"].get(code, {}).get("passed")]
    recent = journal(c, st)
    left = time_left(st)
    return dict(
        st,
        names=NAMES,
        scope=SCOPE,
        blockers=blockers,
        eligible=not blockers and st["mode"] == "CHECKING",
        reading=dict(**desk.count(answers), participants=[row["participant"] for row in answers]),
        recent=recent[-8:][::-1],
        remaining_s=(left + 999) // 1000,
        mode="EXPIRED" if st["mode"] == "LIMITED" and not left else st["mode"],
    )


def admit(c, station, actor, sid, env):
    st = read(c, station)
    if hold := getattr(env.supervisor, "shift_guard", None):
        hold(c, station)
    if reason := refusal(st, actor, env):
        raise Problem(409, reason)
    if st["mode"] == "TRAINING":
        return
    st["used"] += 1
    if st["used"] == st["limit"]:
        st["mode"] = "EXHAUSTED"
    record(c, st, actor, "START", dict(session=sid, batch=st["batch"], ordinal=st["used"]))


def validate_check(b):
    g, scenario = b["group"], b["scenario"]
    require(
        g in ("all", "equipment", "capacity", "documents", "archive") and isinstance(scenario, str),
        422,
        "GROUP",
    )
    require(g not in ("all", "archive") or scenario == "NORMAL", 422, "BAD_SCENARIO")
    options = b.get("options", {})
    require(isinstance(options, dict) and (not options or g in ("capacity", "all")), 422, "OPTIONS")
    if g in ("all", "equipment"):
        require(scenario in devices.SCENARIOS, 422, "BAD_SCENARIO")
    if g in ("all", "capacity"):
        require(scenario in outage.SCENARIOS and set(options) <= set(outage.LIMITS), 422, "BAD_SCENARIO")
        for name, value in options.items():
            low, high = outage.LIMITS[name]
            require(type(value) is int and low <= value <= high, 422, "OPTIONS")
    if g in ("all", "documents"):
        require(
            scenario
            in (
                "NORMAL",
                "MASK_LEAK",
                "DUPLICATE",
                "MISREAD",
                "WRONG_HASH",
                "WRONG_TARGET",
                "REVOKED",
                "WRONG_RECEIPT",
            ),
            422,
            "BAD_SCENARIO",
        )


def begin_check(c, st, b, actor):
    validate_check(b)
    group = b["group"]
    affected = {
        "equipment": ("H01", "H02"),
        "capacity": ("H03", "H08"),
        "documents": ("H04", "H05"),
        "archive": ARCHIVE,
        "all": tuple(NAMES),
    }
    # Invalidate yesterday's approvals before releasing the write lock. An interrupted
    # experiment leaves incomplete checks, never reusable positive results.
    for code in affected[group]:
        old = st["checks"].pop(code, None)
        if old:
            st["results"].pop(old["group"], None)
    record(c, st, actor, "CHECK_BEGIN", dict(group=group, scenario=b["scenario"]))


def run_checks(s, b):
    g, scenario = b["group"], b["scenario"]
    items = {}
    if g in ("all", "equipment"):
        items["equipment"] = devices.run(s, scenario)
    if g in ("all", "capacity"):
        items["capacity"] = outage.run(s, scenario, b.get("options", {}))
    if g in ("all", "documents"):
        items["reading"] = desk.reading(
            scenario if scenario in ("MASK_LEAK", "DUPLICATE", "MISREAD") else "NORMAL"
        )
        items["handoff"] = desk.handoff(
            scenario if scenario in ("WRONG_HASH", "WRONG_TARGET", "REVOKED", "WRONG_RECEIPT") else "NORMAL"
        )
    if g in ("all", "archive"):
        for code in ARCHIVE:
            items[code] = desk.archived(code)
    return items


def merge(st, b, results):
    groups = {
        "equipment": ["H01", "H02"],
        "capacity": ["H03", "H08"],
        "reading": ["H04"],
        "handoff": ["H05"],
    }
    for key, r in results.items():
        st["results"][key] = r
        for code in groups.get(key, [key]):
            good = r["metrics"].get(code.lower() + "_passed", r["passed"])
            st["checks"][code] = dict(
                passed=bool(good),
                name=NAMES[code],
                scenario=b["scenario"],
                group=key,
                source="ARCHIVE" if code in ARCHIVE else "SIMULATION",
                sha256=digest(r),
                time=utc(now()),
            )


def transition(env, c, st, b, actor, results):
    op = b["action"]
    mode = st["mode"]
    info = None
    if op == "ARM":
        require(
            mode in ("TRAINING", "STOPPED", "EXHAUSTED", "CHECKING")
            or (mode == "LIMITED" and not 0 < st["expires_ms"] - ticks() <= 900000),
            409,
            "STOP_FIRST",
        )
        require(type(b["limit"]) is int and 1 <= b["limit"] <= 5, 422, "LIMIT")
        require(
            not c.execute(
                "select 1 from local_session where station=? and state in ('STARTING','RECORDING','CLOSING')",
                (st["station"],),
            ).fetchone(),
            409,
            "WAIT_SEAL",
        )
        st.update(
            baseline(env, st["station"])
            | dict(revision=st["revision"], mode="CHECKING", limit=b["limit"], batch=str(uuid4()))
        )
        info = dict(batch=st["batch"], limit=st["limit"])
    elif op == "CHECK":
        require(mode in ("TRAINING", "CHECKING", "EXHAUSTED", "STOPPED"), 409, "MODE")
        merge(st, b, results)
        info = dict(
            group=b["group"],
            scenario=b["scenario"],
            checks={k: v["passed"] for k, v in st["checks"].items()},
            evidence={k: v["sha256"] for k, v in st["checks"].items()},
        )
    elif op == "REQUEST":
        require(view(c, st)["eligible"], 409, "NOT_READY")
        st.update(mode="PENDING", requester=actor)
    elif op == "APPROVE":
        require(mode == "PENDING", 409, "NO_PENDING")
        require(st["requester"] != actor, 403, "INDEPENDENT_APPROVAL")
        require(env.local.config_hash == st["config"] and env.boot == st["boot"], 409, "PILOT_SCOPE")
        require(not view(c, st)["blockers"], 409, "NOT_READY")
        st.update(mode="LIMITED", approver=actor, expires_ms=ticks() + 900000)
    elif op == "STOP":
        st.update(mode="STOPPED", expires_ms=None)
    else:
        raise Problem(422, "ACTION")
    record(c, st, actor, op, info)
    return view(c, st)

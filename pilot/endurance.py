"""Station-scoped rehearsal history. A failed run alone never changes admission."""

import json

from core.common import Problem, digest, now, require, utc
from edge.runtime import transaction
from pilot import endurance_ledger, gate, watch

FLAGS = dict(simulated=True, field_signed=False, production_open=False)
FORMAT = "endurance-rehearsal/1"
SCENARIOS = {
    "model": dict(
        NORMAL="正常补传",
        FLAPPING="复网后多次断连",
        LOW_DISK="可用空间不足",
        SLOW_UPLINK="上行不足",
        WRONG_RECEIPT="回执错绑",
        SHIFT_GAP="换班许可中断",
    ),
    "samples": dict(
        NORMAL="正常记录",
        MISSING_LINK="缺少网络记录",
        SAMPLE_GAP="采样缺口",
        COUNTER_RESET="累计计数回退",
        NO_DRAIN="积压未下降",
        LINK_FLAP="断网期间短暂复网",
        CLOCK_JUMP="系统时钟跳变",
        BYTE_MISMATCH="字节收支不符",
    ),
}
CHECKS = ("MODEL", "SAMPLES", "LEDGER")


def install(env):
    with transaction(env.edge) as c:
        c.execute(
            "create table if not exists endurance_state(station text primary key,revision integer not null,head text)"
        )
        c.execute("""create table if not exists endurance_event(station text,revision integer,body text not null,result text,
                  primary key(station,revision))""")
        c.execute("""create table if not exists endurance_request(actor text,idem text,fp text not null,response text not null,
                  primary key(actor,idem))""")
        c.executemany(
            "insert into endurance_state values(?,0,null) on conflict(station) do nothing",
            [(site,) for site in gate.OWNERS],
        )


def history(state, events, head):
    link = None
    latest = {}
    site = state["station"]
    require(
        site in gate.OWNERS and state == dict(station=site, revision=len(events), **FLAGS), 409, "STATE"
    )
    for i, e in enumerate(events, 1):
        require(
            e["revision"] == i
            and e["station"] == site
            and e["prev"] == link
            and e["actor"] in watch.CREW
            and e["action"] in (*CHECKS, "ALERT"),
            409,
            "HISTORY",
        )
        latest[e["action"]] = e
        link = digest(e)
    require(link == head, 409, "HISTORY")
    return latest


def load(c, site):
    require(site in gate.OWNERS, 422, "STATION")
    row = c.execute("select revision,head from endurance_state where station=?", (site,)).fetchone()
    state = dict(station=site, revision=row[0], **FLAGS)
    events = [
        json.loads(r[0])
        for r in c.execute("select body from endurance_event where station=? order by revision", (site,))
    ]
    return state, events, history(state, events, row[1])


def info(result):
    return dict(
        scenario=result["scenario"],
        passed=result["passed"],
        summary=result["summary"],
        sha256=digest(result),
    )


def check_result(e, r):
    action = e["action"]
    require(
        all(r[k] is v for k, v in FLAGS.items())
        and r["station"] == e["station"]
        and e["info"] == info(r)
        and type(r["passed"]) is bool
        and r["passed"] == (not r["issues"]),
        409,
        "RESULT",
    )
    m = r["metrics"]
    if action == "LEDGER":
        rows = m["rows"]
        require(
            r["scenario"] == "LEDGER"
            and digest(rows) == m["sha256"]
            and len({x["id"] for x in rows}) == len(rows) == m["checked"]
            and all(
                m[k] == sum(x["status"] == s for x in rows)
                for k, s in (
                    ("verified", "VERIFIED"),
                    ("pending", "PENDING"),
                    ("differences", "DIFFERENCE"),
                )
            )
            and m["verified"] + m["pending"] + m["differences"] == len(rows)
            and r["passed"] == bool(rows and m["verified"] == len(rows) and not m["offline"]),
            409,
            "LEDGER",
        )
    else:
        require(r["scenario"] in SCENARIOS[action.lower()] and m["network_verified"] is False, 409, "SCOPE")


def proof(c, e):
    try:
        return verified_result(c, e)
    except (ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        raise Problem(409, "RESULT") from exc


def verified_result(c, e):
    r = json.loads(
        c.execute(
            "select result from endurance_event where station=? and revision=?",
            (e["station"], e["revision"]),
        ).fetchone()[0]
    )
    check_result(e, r)
    return r


def view(env, c, site):
    state, events, last = load(c, site)
    shift, _ = watch.load(c, site)
    inc = shift["incident"]
    data = {action.lower(): proof(c, last[action]) if action in last else None for action in CHECKS}
    ledger = data["ledger"]
    stale = bool(
        ledger
        and ledger["metrics"]["basis"] != endurance_ledger.basis(endurance_ledger.capture(env, c, site))
    )
    after = last["ALERT"]["revision"] if "ALERT" in last else 0
    failed = any(
        r
        and not r["passed"]
        and last[k.upper()]["revision"] > after
        and (k != "ledger" or (r["metrics"]["checked"] and not stale))
        for k, r in data.items()
    )
    return dict(
        **state,
        **data,
        scenarios=SCENARIOS,
        recent=list(reversed(events[-12:])),
        snapshot=watch.snapshot(env, c, site),
        shift_revision=shift["revision"],
        incident={k: inc[k] for k in ("id", "kind", "at", "times")} if inc else None,
        handover=bool(shift["handover"]),
        can_alert=failed and not watch.blocked(shift),
        ledger_stale=stale,
    )


def save(env, c, b, actor, result):
    site = b["station"]
    action = b["action"]
    state, events, _ = load(c, site)
    require(b["revision"] == state["revision"], 409, "STALE_REVISION")
    if action == "ALERT":
        st, records = watch.load(c, site)
        require(st["revision"] == b["shift_revision"], 409, "SHIFT_CHANGED")
        current = view(env, c, site)
        require(current["can_alert"], 409, "RECHECK_REQUIRED" if current["ledger_stale"] else "NO_ALERT")
        affected = []
        if current["ledger"] and not current["ledger_stale"]:
            affected = [
                row["id"] for row in current["ledger"]["metrics"]["rows"] if row["status"] != "VERIFIED"
            ]
        watch.transition(
            env, c, st, records, dict(action="ALERT", kind="BACKLOG", affected=affected), actor, None
        )
        details = dict(incident=st["incident"]["id"], shift_revision=st["revision"])
    else:
        if action == "LEDGER":
            require(
                endurance_ledger.basis(endurance_ledger.capture(env, c, site))
                == result["metrics"]["basis"],
                409,
                "RECHECK_REQUIRED",
            )
        details = info(result)
    rev = state["revision"] + 1
    event = dict(
        station=site,
        revision=rev,
        action=action,
        at=utc(now()),
        actor=actor,
        info=details,
        prev=digest(events[-1]) if events else None,
    )
    c.execute(
        "insert into endurance_event values(?,?,?,?)",
        (site, rev, gate.encode(event), gate.encode(result) if result else None),
    )
    c.execute("update endurance_state set revision=?,head=? where station=?", (rev, digest(event), site))
    return view(env, c, site)


def guard_resume(env, c, site):
    # Reconcile a reported or newly observed file discrepancy before a supervisor can resume.
    _, _, last = load(c, site)
    entry = last.get("LEDGER")
    if not entry:
        return
    result = proof(c, entry)
    if result["metrics"]["checked"]:
        require(
            result["passed"]
            and result["metrics"]["basis"]
            == endurance_ledger.basis(endurance_ledger.capture(env, c, site)),
            409,
            "LEDGER_REQUIRED",
        )


def export(c, site):
    state, events, _ = load(c, site)
    return dict(
        format=FORMAT,
        at=utc(now()),
        scope=gate.SCOPE,
        **FLAGS,
        state=state,
        events=events,
        head=digest(events[-1]) if events else None,
        results={str(e["revision"]): proof(c, e) for e in events if e["action"] in CHECKS},
    )


def validate_export(doc):
    require(
        doc["format"] == FORMAT
        and tuple(doc["scope"]) == gate.SCOPE
        and all(doc[k] is v for k, v in FLAGS.items()),
        409,
        "SCOPE",
    )
    history(doc["state"], doc["events"], doc["head"])
    results = doc["results"]
    require(
        set(results) == {str(e["revision"]) for e in doc["events"] if e["action"] in CHECKS}, 409, "RESULTS"
    )
    for e in doc["events"]:
        if e["action"] in CHECKS:
            check_result(e, results[str(e["revision"])])

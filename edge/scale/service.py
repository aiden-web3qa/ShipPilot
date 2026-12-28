"""The lab replays relative ticks and raw frames. Timestamps do not claim live hardware readings."""

import json

from core.common import now, require, utc
from core.weight import check
from edge.media.capture import tick
from edge.runtime import bump, event, load, store
from edge.scale.parser import Parser, frame
from edge.scale.window import Window
from edge.tare import FIELDS, facts, grams, net

TRACE = [2251, 2306, 2268, 2280, 2281, 2279, 2280, 2280, 2281, 2280, 2279, 2280, 2280]


def current(c, sid):
    return c.execute(
        "select * from local_weight where tenant='DEMO' and session_id=? and invalidated_seq is null",
        (sid,),
    ).fetchone()


def invalidate(c, row, d, reason):
    seq = event(c, row, "INVALIDATED", {"reason": reason, "version": d.get("last_version")})
    c.execute(
        "update local_weight set invalidated_seq=? where tenant=? and session_id=? and invalidated_seq is null",
        (seq, row["tenant"], row["session_id"]),
    )
    d["weight"] = None


def confirm_empty(c, row, d, values, ref):
    require(
        row["state"] == "RECORDING"
        and d.get("weight")
        and type(values.get("weight_version")) is int
        and values["weight_version"] == d["weight"],
        409,
        "WEIGHT_CHANGED",
    )
    require(set(values) == set(FIELDS) | {"weight_version"}, 422, "MISSING_TARE_FIELDS")
    fields = facts(values, d["sources"])
    require(
        net(d["gross"], *(fields[k]["mg"] for k in FIELDS), confirmed_empty=True) == 0, 422, "NOT_EMPTY"
    )
    proof = dict(ref=ref, fields=fields, weight=d["weight"], operator=d["actor"], at=utc(now()))
    d["empty_proof"] = proof
    event(c, row, "EMPTY_CONFIRMED", proof)
    store(c, row, d)


def version(c, row, d, fields, ref, confirmed_empty=False):
    gross = d["gross"]
    values = [fields[k]["mg"] for k in FIELDS]
    amount = net(gross, *values, confirmed_empty=confirmed_empty)
    ver = d.get("last_version", 0) + 1
    event(
        c,
        row,
        "WEIGHT",
        dict(
            version=ver,
            start_seq=d["start_seq"],
            lock_seq=d["lock_seq"],
            sources=fields,
            gross_mg=gross,
            net_mg=amount,
            actor=d["actor"],
            tare_ref=ref,
        ),
    )
    c.execute(
        "insert into local_weight values(?,?,?,?,NULL,?,?,?,?,?,?)",
        (row["tenant"], row["session_id"], ver, d["lock_seq"], gross, *values, amount, ref),
    )
    d.update(weight=ver, last_version=ver, net=amount, fields=fields, ref=ref)


def set_tare(c, row, d, body):
    require(d.get("weight"), 409, "REWEIGH_REQUIRED")
    ref = body["tare_record_id"]
    fields = facts(body, d["sources"])
    result = c.execute(
        "insert or ignore into tare_record values(?,?,?,?,?,?)",
        (row["tenant"], row["session_id"], ref, d["actor"], utc(now()), json.dumps(fields)),
    )
    require(result.rowcount, 409, "TARE_ALREADY_USED")
    proof = d.pop("empty_proof", None)
    confirmed = bool(
        proof
        and proof["ref"] == ref
        and proof["operator"] == d["actor"]
        and proof["weight"] == d["weight"]
        and proof["fields"] == fields
    )
    invalidate(c, row, d, "SET_TARE / " + ref)
    version(c, row, d, fields, ref, confirmed_empty=confirmed)
    return check(payload(c, row, d))


def payload(c, row, d):
    samples = c.execute(
        "select * from sample where tenant=? and session_id=? and seq between ? and ? order by seq",
        (row["tenant"], row["session_id"], d["gross_first"], d.get("import_end_seq", d["lock_seq"])),
    )
    trace = [
        dict(
            ts_ms=r["ts_ms"],
            mono_ms=r["mono_ms"],
            weight_g=grams(r["weight_mg"]),
            seq=r["seq"],
            stable=bool(r["stable"]),
            device_seq=r["device_seq"],
            device_stable=None if r["device_stable"] is None else bool(r["device_stable"]),
            window_epoch=r["window_epoch"],
        )
        for r in samples
    ]
    vals = {k: grams(x["mg"]) for k, x in d["fields"].items()}
    return dict(
        **vals,
        gross_weight_g=grams(d["gross"]),
        net_weight_g=grams(d["net"]),
        has_ice_pack=None if vals["ice_g"] is None else vals["ice_g"] > 0,
        weighed_at=d["locked_at"],
        tare_source="UNKNOWN" if d["net"] is None else "MEASURED",
        weight_version=d["weight"],
        lock_seq=d["lock_seq"],
        tare_record_id=d["ref"],
        weighing_trace_json=trace,
    )


def replay(c, sid, scenario, measurements=None, *, gross_trace=None):
    row, d = load(c, sid)
    require(scenario in ("standard", "disconnect", "drift", "overload", "unload"), 422, "SCENARIO")
    if scenario == "unload":
        require(row["state"] in ("CLOSING", "SEALED"), 409, "NOT_CLOSING")
        event(c, row, "REMOVED", dict(raw=frame(None, "0").hex()))
        return
    require(row["state"] == "RECORDING", 409, "NOT_RECORDING")
    w = Window()
    w.epoch = d.get("epoch", 0) + 1
    p = Parser()
    seq = d.get("sample_seq", 0)
    serial = d.get("serial", 0)
    t = d.get("scale_tick", tick())
    real = int(now().timestamp() * 1000)

    def ingest(i, value, part, mode="S"):
        nonlocal seq, serial, t
        raw = frame(i, str(value), mode=mode)
        reading = p.feed(raw)[0]
        t += 100
        serial += 1
        outcome = w.push(reading, t)
        valid = not reading.error and outcome != "DUPLICATE"
        if valid:
            seq += 1
            c.execute(
                "insert into sample values(?,?,?,?,?,?,?,?,?,?)",
                (
                    row["tenant"],
                    sid,
                    seq,
                    w.epoch,
                    i,
                    t,
                    real + (t - d["t0"]),
                    reading.mg,
                    reading.stable,
                    int(outcome == "LOCK"),
                ),
            )
            d["reading"] = reading.mg
        c.execute(
            "insert into raw_scale values(?,?,?,?,?,?,?,?)",
            (row["tenant"], sid, serial, reading.raw, t, seq if valid else None, outcome, part),
        )
        return outcome

    if scenario == "standard":
        require(not d.get("weight"), 409, "REWEIGH_FIRST")
        d["sources"] = {}
        if measurements is None:
            measurements = {"packaging_g": 180, "ice_g": 300, "other_tare_g": 0}
        require(set(measurements) == set(FIELDS), 422, "MISSING_TARE_FIELDS")
        for part in FIELDS:
            v = measurements[part]
            require(
                v is None or type(v) is int and (v == 0 or 20 <= v <= 30000), 422, "SIM_SCALE_RANGE", part
            )
            if not v:
                continue
            ingest(0, 0, part)
            for i in range(1, 11):
                ingest(i, v, part)
            require(w.lock == v * 1000, 409, "BAD_REFERENCE")
            d["sources"][part] = dict(
                mg=w.lock, first=seq - 9, last=seq, actor=d["actor"], at=utc(now()), session_id=sid
            )
            event(c, row, "TARE_SAMPLE", dict(part=part, **d["sources"][part]))
            w.reset()
        ingest(0, 0, "gross")
        d["gross_first"] = seq + 1
        for i, v in enumerate(TRACE if gross_trace is None else gross_trace, 1):
            ingest(i, v, "gross")
        require(w.lock is not None, 409, "NO_LOCK")
        d.update(gross=w.lock, lock_seq=seq, start_seq=seq - 9, locked_at=utc(now()))
        version(c, row, d, {k: dict(mg=None, source="UNKNOWN") for k in FIELDS}, None)
    else:
        require(d.get("weight"), 409, "NO_LOCK")
        w.epoch = d["epoch"]
        w.lock = d["gross"]
        w.zero = True
        w.last = t
        if scenario == "drift":
            for i in range(14, 17):
                outcome = ingest(i, 2300, "gross")
            require(outcome == "REVOKE", 409, "STILL_LOCKED")
        elif scenario == "overload":
            ingest(14, 0, "gross", "OL")
        else:
            w.reset()
        invalidate(c, row, d, scenario)
    d.update(sample_seq=seq, serial=serial, scale_tick=t, epoch=w.epoch)
    bump(c, row, "RECORDING")
    store(c, row, d)

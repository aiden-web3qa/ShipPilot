"""RC-02 re-scan and component weighing. No fixed target weights on the USB path."""

from edge.scale.window import CFG, Window
from pilot import field_serial as wire
from pilot import rc_capture_serial as sensor
from pilot.devices import LIMIT_G
from pilot.field_record import require

LABELS = dict(packaging="外箱与包材", ice="冰袋", other="其他辅材", product="商品")
PHASES = ("BEFORE", "LOAD", "AFTER")
FAULTS = (
    "WRONG_BARCODE",
    "MULTIPLE_SCANS",
    "SCAN_DISCONNECT",
    "SCALE_DISCONNECT",
    "UNSTABLE",
    "NO_ZERO",
    "REVOKED",
    "MASS_MISMATCH",
)
RESCAN = f"保持封箱。点击确认后，5 秒内复扫本退件标签 {sensor.TRACKING}。"


class Virtual(sensor._Sim):
    """Virtual 10 Hz scale clock, independent of browser response time."""

    def __init__(self, fault, confirm, origin, gross_g, ice, other):
        super().__init__(fault)
        self.confirm = confirm
        self.tick = origin + 300 * wire.MS
        self.weights = dict(packaging=180, ice=300 if ice else 0, other=60 if other else 0)
        self.weights["product"] = (
            gross_g - sum(self.weights.values()) + (5 if fault == "MASS_MISMATCH" else 0)
        )

    def chunks(self, phase, grams, position, message):
        self.confirm(RESCAN if phase == "SCAN" else message)
        grams = self.weights.get(position, 0)
        first = None
        start = self.tick
        for ns, data in super().chunks(phase, grams, position, message):
            if first is None:
                first = ns
            self.tick = start + ns - first
            if position == "packaging":
                if phase == "AFTER" and self.scenario == "NO_ZERO":
                    data = data.replace(b"0.000", b"0.001")
                if phase == "LOAD":
                    if self.scenario == "SCALE_DISCONNECT":
                        raise wire._Abort("SCALE_DISCONNECT")
                    if self.scenario == "UNSTABLE":
                        data = data.replace(b"ST,", b"US,")
                    if self.scenario == "REVOKED" and ns - first >= 1000 * wire.MS:
                        data = data.replace(b"0.180", b"0.198")
            yield self.tick, data


def _weight(driver, protocol, name, origin):
    """Three physical phases. Each lock needs three more samples with no revocation."""
    label = LABELS[name]
    window = Window()
    window.reset(zero=False)
    unit = None
    locked = None
    trace = []
    lock_ms = None
    for phase, message in zip(
        PHASES,
        (
            f"{label}称量前，请清空秤面，确认回零。",
            f"只将{label}放至秤面中央，读数稳定后确认，等待锁定。",
            f"请移走{label}，待秤面回零后确认。",
        ),
        strict=True,
    ):
        if phase == "LOAD":
            window.reset(zero=True)
        count = 0
        first = None
        for ns, value, current in wire._readings(protocol, driver.chunks(phase, 0, name, message)):
            if unit is not None and current != unit:
                raise wire._Abort("UNIT_CHANGED")
            unit = current
            if value.stable is not True:
                raise wire._Abort("UNSTABLE")
            ms = (ns - origin) // wire.MS
            if first is None:
                first = ms
            trace.append(
                dict(
                    phase=phase,
                    at_ms=ms,
                    mg=value.mg,
                    stable=value.stable,
                    unit=current.decode("ascii"),
                    seq=value.seq,
                )
            )
            if phase != "LOAD":
                require(value.mg == 0, "NO_ZERO")
                count += 1
                if count >= 3:
                    break
                continue
            require(value.mg > 0, "UNLOADED")
            state = window.push(value, ms - first)
            if state == "LOCK":
                locked = window.lock
                lock_ms = ms
            elif state == "REVOKE":
                raise wire._Abort("REVOKED")
            elif locked is not None:
                count = count + 1 if abs(value.mg - locked) <= CFG["revoke_over_g"] * 1000 else 0
                if count == CFG["revoke_count"]:
                    break
        require(count == (CFG["revoke_count"] if phase == "LOAD" else 3), "SCALE_TIMEOUT")
    require(locked is not None, "SCALE_TIMEOUT")
    return dict(item=name, state="LOCKED", g=locked // 1000, at_ms=lock_ms, trace=trace)


def collect(driver, protocol, origin, confirm, clock, ice, other):
    scan_ns = sensor.scan(driver, lambda tick: True)
    events = {"scan": (scan_ns - origin) // wire.MS}
    confirm("请展示未拆封的退件、运单和封口，核对退件与当前交接单一致，确认后再开箱。")
    events["outside"] = clock()
    confirm("请在双机位范围内连续拆包，完整展示开箱后的内件和封口，再确认。")
    events["opened"] = clock()
    rows = []
    for name, label in LABELS.items():
        if (name == "ice" and not ice) or (name == "other" and not other):
            confirm(f"请展示包内物品，确认本包确实没有{label}。若有或无法确认，请中止并登记复核。")
            row = dict(item=name, state="ABSENT", g=0, at_ms=clock(), trace=[])
        else:
            row = _weight(driver, protocol, name, origin)
        rows.append(row)
        events[name] = row["at_ms"]
    driver.check()
    return rows, events


def _replay(row, protocol, previous):
    """Replay raw observations through the bench parser, lock and zero checks."""
    weight = row["g"]
    name = row["item"]
    trace = row["trace"]
    event = row["at_ms"]
    require(type(weight) is int and type(event) is int and event > previous, "INTAKE_ORDER")
    if row["state"] == "ABSENT":
        require(name in ("ice", "other") and weight == 0 and trace == [], "INTAKE_ABSENCE")
        return event
    require(
        row["state"] == "LOCKED"
        and weight > 0
        and type(trace) is list
        and 0 < len(trace) <= wire.MAX_CHUNKS + 6,
        "INTAKE_TRACE",
    )
    start = {}
    # The bench compares calibrated reference pieces. Here the reference is
    # only for replay; trace_ok independently derives the lock and checks it.
    replay = wire._row(weight, name)
    for reading in trace:
        at = reading["at_ms"]
        phase = reading["phase"]
        require(type(at) is int and at > previous and phase in PHASES, "INTAKE_ORDER")
        previous = at
        first = start.setdefault(phase, at)
        replay["trace"].append(
            dict(
                phase=phase,
                mono_ms=at - first,
                mg=reading["mg"],
                unit=reading["unit"],
                seq=reading["seq"],
                stable=reading["stable"],
            )
        )
    require(tuple(start) == PHASES, "INTAKE_ORDER")
    replay.update(
        locked_g=weight,
        error_g=0,
        lock_ms=event - start["LOAD"],
        zero_before=True,
        zero_after=True,
        passed=True,
    )
    require(wire.trace_ok(replay, protocol), "INTAKE_TRACE")
    return previous


def evaluate(rows, protocol, events, gross):
    require([r["item"] for r in rows] == list(LABELS), "INTAKE_ITEMS")
    require(
        all(type(v) is int for v in events.values())
        and 0 <= events["scan"] < events["outside"] < events["opened"],
        "INTAKE_ORDER",
    )
    previous = events["opened"]
    weights = {}
    for row in rows:
        name = row["item"]
        require(row["at_ms"] == events[name], "INTAKE_ORDER")
        previous = _replay(row, protocol, previous)
        weights[name + "_g"] = row["g"]
    require(previous < events["inspection"], "INTAKE_ORDER")
    delta = sum(weights.values()) - gross
    tare = sum(weights.values()) - weights["product_g"]
    require(abs(delta) <= LIMIT_G and gross > tare, "MASS_MISMATCH")
    return weights | dict(gross_g=gross, tare_g=tare, net_g=gross - tare, delta_g=delta)

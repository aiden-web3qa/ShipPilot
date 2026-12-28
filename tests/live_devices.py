"""No local device discovery. Exercise deterministic monitor probes and cancellation."""

import json
import os
from pathlib import Path
from threading import Event, Thread

import pytest

from pilot import field_camera, field_serial
from pilot.live_devices import SCENARIOS, Devices


class Clock:
    def __init__(self):
        self.ms = 10000

    def __call__(self):
        return self.ms / 1000

    def advance(self, ms):
        self.ms += ms


def serial():
    return dict(
        protocol=field_serial.ASCII,
        scanner=dict(vid=10, pid=11, serial="sc-PRIVATE"),
        scale=dict(vid=10, pid=11, serial="wg-PRIVATE"),
    )


def cameras():
    return json.loads(
        Path("config/sites/field_camera.example.json")
        .read_text("utf8")
        .replace("vid_0000", "vid_0010")
        .replace("replace", "private")
    )


def ports():
    return [dict(port=k, **serial()[kind]) for k, kind in (("COM7", "scale"), ("COM4", "scanner"))]


def views():
    return [cameras()[k] for k in ("side", "top")]


def reject_leak(snapshot):
    data = json.dumps(snapshot, allow_nan=False).lower()
    for term in ("private", "com7", "com4", "device_pnp", "\\users", "vid_", "passwd", "camera-secret"):
        assert term not in data


def settle(d, c):
    snap = d.poll()
    assert snap["state"] == "VERIFYING" and not snap["ready"]
    c.advance(249)
    assert not d.poll(force=True)["ready"]
    c.advance(1)
    state = d.poll()
    assert state["ready"] and state["state"] == "READY" and state["issues"] == []
    return state


def test_live_fresh_identity_confirmation():
    c = Clock()
    dev = Devices(clock=c)
    assert dev.snapshot()["state"] == "STARTING"
    state = settle(dev, c)
    assert state["retry_ms"] == 1000 and not state["probing"]
    assert state["serial_simulated"] and state["camera_simulated"]
    c.advance(1000)
    assert dev.poll()["epoch"] == state["epoch"]
    assert dev.poll(force=True)["ready"]
    assert not dev.stop()["ready"]
    assert dev.stop() == dev.poll() == dev.snapshot()


@pytest.mark.parametrize(
    "reason", ("DISCONNECT", "WRONG_DEVICE", "DUPLICATE", "CAMERA_DISCONNECT", "CAMERA_SWAP")
)
def test_live_loss_and_reconnect(reason):
    c = Clock()
    dev = Devices(clock=c)
    prior = settle(dev, c)
    assert not dev.simulate(reason)["ready"]
    lost = dev.poll()
    assert not lost["ready"] and lost["epoch"] > prior["epoch"]
    assert lost["state"] == "OFFLINE" and lost["issues"] and lost["retry_ms"] == 500
    dev.simulate("NORMAL")
    c.advance(499)
    assert dev.poll(force=True)["state"] == "OFFLINE"
    c.advance(1)
    good = settle(dev, c)
    assert good["failures"] == 0 and good["rebinds"] == 0
    reject_leak(good)


def test_live_retry_delays():
    c = Clock()
    d = Devices(clock=c)
    d.simulate("DISCONNECT")
    for i, delay in enumerate((500, 1000, 2000, 4000, 8000, 8000, 8000)):
        state = d.poll(force=True)
        assert state["retry_ms"] == delay and state["failures"] == i + 1
        c.advance(delay - 1)
        assert d.poll(force=True)["retry_ms"] == 1
        c.advance(1)
    d.simulate("NORMAL")
    settle(d, c)
    assert d.fault("SCAN_DISCONNECT")["retry_ms"] == 500


def test_live_unstable_does_not_reset_backoff():
    c = Clock()
    d = Devices(clock=c)
    d.fault("WRONG_DEVICE")
    c.advance(500)
    assert d.poll()["state"] == "VERIFYING"
    d.simulate("WRONG_DEVICE")
    c.advance(250)
    assert d.poll()["retry_ms"] == 1000


def test_live_port_swap_and_restore():
    c = Clock()
    d = Devices(clock=c)
    epoch = settle(d, c)["epoch"]
    for n, scenario in enumerate(("PORT_SWAP", "NORMAL"), 1):
        d.simulate(scenario)
        snapshot = settle(d, c)
        assert snapshot["rebinds"] == n and snapshot["epoch"] > epoch
        reject_leak(snapshot)
        assert d.poll(force=True)["rebinds"] == n
        epoch = snapshot["epoch"]


def test_live_unknown_fault_is_redacted():
    c = Clock()
    d = Devices(clock=c)
    r = d.fault("camera-secret passwd COM7")
    assert r["issues"] == ["DEVICE_FAULT"]
    r["issues"][0] = "PRIVATE"
    reject_leak(d.snapshot())
    with pytest.raises(ValueError, match="SCENARIO"):
        d.simulate("../bad")
    assert d.snapshot()["scenario"] in SCENARIOS


def test_live_idle_snapshots_expire():
    c = Clock()
    d = Devices(clock=c)
    epoch = settle(d, c)["epoch"]
    c.advance(15001)
    s = d.snapshot()
    assert not s["ready"] and s["epoch"] > epoch
    settle(d, c)


@pytest.mark.parametrize(
    "serial_live,camera_live", [(True, True), (True, False), (False, True), (False, False)]
)
def test_live_group_separation(monkeypatch, serial_live, camera_live):
    c = Clock()
    calls: list[str] = []

    def scanners():
        calls.append("serial")
        return ports()

    def cameras_probe():
        calls.append("camera")
        return views()

    monkeypatch.setattr(field_serial, "list_devices", scanners)
    monkeypatch.setattr(field_camera, "list_devices", cameras_probe)
    d = Devices(serial() if serial_live else None, cameras() if camera_live else None, clock=c)
    assert not calls
    if camera_live or serial_live:
        with pytest.raises(ValueError, match="SIMULATION_ONLY"):
            d.simulate("DISCONNECT")
    snap = settle(d, c)
    assert calls.count("serial") == 2 * serial_live and calls.count("camera") == 2 * camera_live
    assert snap["serial_simulated"] is not serial_live and snap["camera_simulated"] is not camera_live
    reject_leak(snap)


@pytest.mark.parametrize(
    "edit",
    [
        lambda s, c: s[0].update(serial="another"),
        lambda s, c: s[0].update(vid=111),
        lambda s, c: s[0].update(pid=111),
        lambda s, c: s.append(dict(s[0], port="COM1")),
        lambda s, c: s[0].update(port="COM4"),
        lambda s, c: s[0].update(port="COM0"),
        lambda s, c: s[0].update(port="socket://camera-secret"),
        lambda s, c: s.clear(),
        lambda s, c: c.pop(),
        lambda s, c: c.append(c[0].upper()),
        lambda s, c: c.__setitem__(0, "camera-secret"),
    ],
)
def test_live_untrusted_inventory(edit):
    ids, names = ports(), views()
    edit(ids, names)
    d = Devices(serial(), cameras(), probe=lambda: (ids, names))
    state = d.poll()
    assert state["state"] == "OFFLINE" and state["issues"]
    reject_leak(state)


def test_live_permutation_and_real_rebind():
    ids, names = ports(), views()
    c = Clock()
    supplied = serial()
    d = Devices(supplied, cameras(), clock=c, probe=lambda: (ids, names))
    supplied["scanner"]["serial"] = "different"
    ready = settle(d, c)
    ids.reverse()
    names.reverse()
    names[0] = names[0].upper()
    assert d.poll(force=True)["epoch"] == ready["epoch"]
    ids[0]["port"] = "COM18"
    first = d.poll(force=True)
    assert not first["ready"] and first["epoch"] > ready["epoch"]
    c.advance(250)
    ids[0]["port"] = "COM19"
    assert not d.poll()["ready"]
    c.advance(250)
    now = d.poll()
    assert now["ready"] and now["rebinds"] == 1
    reject_leak(now)


def test_live_probe_failure_and_automatic_retry():
    c = Clock()
    count = 0

    def probe():
        nonlocal count
        count += 1
        if count == 1:
            raise OSError("private COM4 passwd")
        return ports(), views()

    d = Devices(serial(), cameras(), clock=c, probe=probe)
    snap = d.poll()
    assert snap["state"] == "OFFLINE" and not snap["ready"]
    reject_leak(snap)
    c.advance(500)
    settle(d, c)
    assert count == 3


@pytest.mark.parametrize("action", ["stop", "fault", "simulate"])
def test_live_probe_race(action):
    started, release = Event(), Event()
    calls: list[int] = []

    def probe():
        calls.append(1)
        started.set()
        if not release.wait(10):
            raise OSError
        return ports(), views()

    c = Clock()
    d = Devices(clock=c, probe=probe)
    thread = Thread(target=d.poll)
    thread.start()
    try:
        assert started.wait(3)
        active = d.poll(force=True)
        assert active["probing"] and not active["ready"] and len(calls) == 1
        if action == "stop":
            d.stop()
        elif action == "fault":
            d.fault("SERIAL_IO")
        else:
            d.simulate("DISCONNECT")
    finally:
        release.set()
        thread.join(3)
    state = d.snapshot()
    assert not thread.is_alive() and not state["ready"] and not state["probing"]
    assert state["state"] != "VERIFYING"
    assert state["epoch"] > active["epoch"]


def test_live_stop_is_final():
    c = Clock()
    d = Devices(clock=c)
    initial = d.stop()
    assert initial["state"] == "STOPPED" and not initial["ready"]
    c.advance(10000)
    assert initial == d.fault("offline") == d.simulate("PORT_SWAP") == d.poll(force=True)


def test_live_pause_and_recheck_after_long_capture():
    c = Clock()
    ids = ports()
    calls: list[int] = []

    def probe():
        calls.append(c.ms)
        return ids, views()

    d = Devices(serial(), cameras(), clock=c, probe=probe)
    assert not d.pause()["paused"]
    epoch = settle(d, c)["epoch"]
    assert d.pause()["state"] == "PAUSED"
    for _ in range(60):
        c.advance(1000)
        assert not d.poll(force=True)["ready"] and d.snapshot()["epoch"] == epoch
    assert len(calls) == 2
    current = d.resume()
    assert current["ready"] and current["epoch"] == epoch and len(calls) == 3
    d.pause()
    ids[0]["port"] = "COM23"
    current = d.resume()
    assert current["epoch"] > epoch and current["state"] == "VERIFYING"
    c.advance(250)
    assert d.poll()["ready"]


def test_live_fault_while_paused():
    c = Clock()
    d = Devices(clock=c)
    prior = settle(d, c)
    d.pause()
    d.fault("SCALE_DISCONNECT")
    c.advance(5000)
    assert d.poll()["state"] == "OFFLINE"
    snap = d.resume()
    assert snap["epoch"] > prior["epoch"] and not snap["ready"]
    c.advance(250)
    assert d.poll()["ready"]
    d.pause()
    assert d.stop()["state"] == "STOPPED"
    assert not d.resume()["ready"]


def test_live_probe_deadline():
    c = Clock()

    def probe():
        c.advance(30001)
        return ports(), views()

    d = Devices(serial(), cameras(), clock=c, probe=probe)
    assert d.poll()["issues"] == ["DEVICE_TIMEOUT"]


def test_live_100_recovery_epochs():
    c = Clock()
    d = Devices(clock=c)
    seen = set()
    state = settle(d, c)
    for n in range(100):
        assert state["epoch"] not in seen
        seen.add(state["epoch"])
        assert d.pause()["paused"]
        reason = ("SERIAL_IO", "CAMERA_CHECK", "SCALE_DISCONNECT")[n % 3]
        failed = d.fault(reason)
        assert failed["epoch"] not in seen and failed["issues"] == [reason]
        assert not d.resume()["ready"]
        c.advance(failed["retry_ms"])
        state = settle(d, c)
        assert state["epoch"] not in seen and state["ready"]
    assert len(seen) == 100


def test_live_virtual_day_inventory():
    # 86,400 one-second scheduler ticks. These are not elapsed wall seconds.
    c = Clock()
    d = Devices(clock=c)
    changes = {
        3600: "DISCONNECT",
        3660: "NORMAL",
        7200: "PORT_SWAP",
        10800: "NORMAL",
        20000: "WRONG_DEVICE",
        20120: "NORMAL",
        40000: "CAMERA_DISCONNECT",
        40020: "NORMAL",
        50000: "DUPLICATE",
        50010: "NORMAL",
    }
    for i in range(30):
        changes[60000 + i * 3] = "DISCONNECT"
        changes[60001 + i * 3] = "NORMAL"
    events: list[dict] = []
    states: dict[str, int] = {}
    maximum = 0
    initial = c.ms
    for tick in range(86400):
        if tick in changes:
            d.simulate(changes[tick])
        s = d.poll()
        maximum = max(maximum, s["retry_ms"])
        state = s["state"]
        states[state] = 1 + states.get(state, 0)
        if not events or events[-1]["state"] != state:
            events.append(dict(second=tick, state=state, epoch=s["epoch"], scenario=s["scenario"]))
        if s["ready"]:
            assert s["scenario"] in ("NORMAL", "PORT_SWAP")
        c.advance(1000)
    assert c.ms - initial == 86400000 and sum(states.values()) == 86400
    assert states["OFFLINE"] >= 210 and states["READY"] > 85000 and maximum == 8000
    assert d.snapshot()["ready"] and d.snapshot()["rebinds"] == 2
    assert sum(e["state"] == "OFFLINE" for e in events) == 34
    data = dict(
        virtual_clock=True,
        simulated=True,
        physical_usb=False,
        station="ST-03",
        seconds=(c.ms - initial) // 1000,
        interval_ms=1000,
        polls=sum(states.values()),
        states=states,
        events=events,
        max_retry_ms=maximum,
        final=d.snapshot(),
    )
    reject_leak(data)
    if root := os.getenv("LIVE_REPORT"):
        out = Path(root)
        out.mkdir(exist_ok=True, parents=True)
        (out / "device-day.json").write_text(json.dumps(data, indent=2) + "\n", "utf8")

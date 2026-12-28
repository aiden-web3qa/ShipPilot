"""USB bench with a virtual VCP, without touching host ports."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from edge.scale.parser import frame
from pilot import field_serial as fs

PROFILE = Path("config/sites/field_serial.example.json")


def profile():
    c = json.loads(PROFILE.read_bytes())
    c["scanner"]["serial"] = "PRIVATE-SCANNER"
    c["scale"]["serial"] = "PRIVATE-SCALE"
    return c


def ports(c):
    return [
        SimpleNamespace(device=f"COM{n}", serial_number=c[k]["serial"], vid=c[k]["vid"], pid=c[k]["pid"])
        for n, k in enumerate(["scanner", "scale"], 11)
    ]


def test_H02_serial_bench():
    callbacks: list[int] = []
    data = fs.run_serial(on_scan=callbacks.append)
    assert callbacks and len(callbacks) == 1 and isinstance(callbacks[0], int)
    assert data["passed"] and data["simulated"] and data["issues"] == []
    assert data["tracking"] == "OUT-0081" and data["locked_g"] == 2280
    assert data["parcel"]["scan_to_lock_ms"] == 1461
    assert not data["field_signed"] and not data["production_open"]
    assert [(r["reference_g"], r["position"]) for r in data["calibration"]] == [
        (g, pos) for g in (500, 2280, 4800) for pos in ("中心", "偏载")
    ]
    for r in data["calibration"] + [data["parcel"]]:
        assert fs.trace_ok(r, data["protocol"])
        assert r["zero_before"] and r["zero_after"] and r["passed"]
        assert r["error_g"] == 0 and r["lock_ms"] == 900
        assert len([s for s in r["trace"] if s["phase"] == "LOAD"]) >= 10
        assert r["trace"][-1]["mg"] == 0
    assert "ST,GS" not in json.dumps(data)


@pytest.mark.parametrize(
    ("scenario", "reason"),
    [
        ("SCAN_DISCONNECT", "SCAN_DISCONNECT"),
        ("SCALE_DISCONNECT", "SCALE_DISCONNECT"),
        ("SCALE_DRIFT", "SCALE_DRIFT"),
        ("WRONG_DEVICE", "WRONG_DEVICE"),
        ("WRONG_BARCODE", "WRONG_BARCODE"),
        ("OVERLOAD", "OVERLOAD"),
        ("NO_ZERO", "NO_ZERO"),
        ("BAD_CRC", "CRC"),
        ("OTHER", "SERIAL_SCENARIO"),
    ],
)
def test_H02_injected_faults(scenario, reason):
    fired: list[int] = []
    data = fs.run_serial(scenario=scenario, on_scan=fired.append)
    assert not data["passed"] and data["issues"] == [reason] and data["failed_step"]
    assert not fired and data["locked_g"] is None
    if scenario == "SCALE_DRIFT":
        assert data["calibration"][-1]["error_g"] == 5
    assert fs.run_serial()["passed"]


@pytest.mark.parametrize("callback", [lambda _t: False, lambda _t: 1 / 0])
def test_H02_no_weigh_after_callback_failure(callback):
    r = fs.run_serial(on_scan=callback)
    assert not r["passed"] and len(r["calibration"]) == 6 and r["parcel"] is None
    assert r["issues"] == ["SCAN_CALLBACK"]


@pytest.mark.parametrize(
    "change",
    [
        lambda c: c.update(port="COM1"),
        lambda c: c.update(protocol="AUTO"),
        lambda c: c["scale"].update(vid=True),
        lambda c: c["scale"].update(serial=""),
        lambda c: c["scale"].update(pid=70000),
        lambda c: c["scanner"].update(port="COM4"),
        lambda c: c["scanner"].update(serial=c["scale"]["serial"]),
    ],
)
def test_H02_bad_config_fails_closed(change):
    c = profile()
    change(c)
    with pytest.raises(ValueError, match="SERIAL_CONFIG"):
        fs.validate_config(c)
    r = fs.run_serial(c, on_step=lambda _m: True)
    assert not r["simulated"] and not r["passed"] and r["issues"] == ["SERIAL_CONFIG"]


class Driver:
    def __init__(self, monkeypatch, protocol="ST-GS-ASCII-1"):
        self.cfg = profile()
        self.cfg["protocol"] = protocol
        self.ids = ports(self.cfg)
        self.opened = []
        self.now = 10**12
        self.events = []
        self.scan = b"OUT-0081\r\n"
        self.steps = iter([v for g in (500, 500, 2280, 2280, 4800, 4800, 2280) for v in [0, g, 0]])
        self.tick_ns = 100_000_000
        monkeypatch.setattr(fs, "_driver", lambda: (self.open, lambda: self.ids))
        monkeypatch.setattr(fs, "_ns", lambda: self.now)
        monkeypatch.setattr(
            fs,
            "_watchdog",
            lambda config, on_step, on_scan: (
                fs._local_devices() if config is None else fs._attempt(config, "NORMAL", on_step, on_scan)
            ),
        )

    def open(self, **kwargs):
        assert kwargs["baudrate"] == 9600 and 0 < kwargs["timeout"] <= 0.1
        assert kwargs["parity"] == "N" and kwargs["bytesize"] == 8 and kwargs["stopbits"] == 1
        assert kwargs["port"] in ("COM11", "COM12")
        handle = Port(self, kwargs["port"])
        self.opened.append(handle)
        return handle

    def run(self, **kwargs):
        return fs.run_serial(self.cfg, on_step=kwargs.pop("on_step", self.events.append), **kwargs)


class Port:
    def __init__(self, wire, name):
        self.wire = wire
        self.scale = name == "COM12"
        self.closed = False
        self.data = b""
        self.seq = 0
        self.grams = 0

    def close(self):
        self.closed = True

    def reset_input_buffer(self):
        self.data = b""
        if self.scale:
            self.grams = next(self.wire.steps)
        else:
            self.data = self.wire.scan

    @property
    def in_waiting(self):
        return len(self.data)

    def read(self, n):
        assert not self.closed
        if self.scale and not self.data:
            self.wire.now += self.wire.tick_ns
            self.seq += 1
            if self.wire.cfg["protocol"] == "ST-GS-ASCII-1":
                self.data = f"ST,GS,+  {self.grams / 1000:.3f}kg\r\n".encode()
            else:
                self.data = frame(self.seq, str(self.grams))
        if not self.data:
            self.wire.now += 10_000_000
        data, self.data = self.data[:n], self.data[n:]
        return data


@pytest.mark.parametrize("protocol", ["ST-GS-ASCII-1", "BRIDGE-CRC32-1"])
def test_H02_virtual_vcp_handles_timing_and_cleanup(monkeypatch, protocol):
    wire = Driver(monkeypatch, protocol)
    assert fs.list_devices() == [
        {"port": "COM11", **wire.cfg["scanner"]},
        {"port": "COM12", **wire.cfg["scale"]},
    ]
    assert not wire.opened
    at = []

    def scan(t):
        at.append((t, wire.now, len(wire.events)))

    data = wire.run(on_scan=scan)
    assert data["passed"] and not data["simulated"] and data["locked_g"] == 2280
    assert data["parcel"]["scan_to_lock_ms"] == 1450
    assert all(fs.trace_ok(row, protocol) for row in data["calibration"] + [data["parcel"]])
    assert len(at) == 1 and at[0][0] == at[0][1] and at[0][2] == 19
    assert len(wire.events) == 22
    assert len(wire.opened) == 2 and all(p.closed for p in wire.opened)
    assert "PRIVATE-" not in json.dumps(data)
    assert not data["field_signed"] and not data["production_open"]


@pytest.mark.parametrize(
    "edit",
    [
        lambda ids: ids.reverse() or ids.pop(),
        lambda ids: ids.append(ids[1]),
        lambda ids: setattr(ids[0], "device", "COM12"),
        lambda ids: setattr(ids[0], "device", "socket://test"),
        lambda ids: setattr(ids[1], "vid", 1),
        lambda ids: setattr(ids[1], "serial_number", None),
    ],
)
def test_H02_identity_before_open(monkeypatch, edit):
    wire = Driver(monkeypatch)
    edit(wire.ids)
    assert wire.run()["issues"] == ["WRONG_DEVICE"] and not wire.opened


@pytest.mark.parametrize(
    "bad,issue",
    [
        (b"OUT-0081\r\nOUT-0081\r\n", "MULTIPLE_SCANS"),
        (b"OUT-0081\r\nX", "MULTIPLE_SCANS"),
        (b"\xff\r\n", "INVALID_BARCODE"),
        (b"OUT-00", "PARTIAL_TIMEOUT"),
        (b"", "SCAN_TIMEOUT"),
    ],
)
def test_H02_serial_bad_barcode(monkeypatch, bad, issue):
    wire = Driver(monkeypatch)
    wire.scan = bad
    assert wire.run()["issues"] == [issue] and all(p.closed for p in wire.opened)


def test_H02_disconnect_during_prompt(monkeypatch):
    wire = Driver(monkeypatch)

    def unplug(msg):
        wire.ids[0].device = "COM10"

    assert wire.run(on_step=unplug)["issues"] == ["WRONG_DEVICE"]
    assert all(p.closed for p in wire.opened)


def test_H02_require_real_interactive(monkeypatch):
    wire = Driver(monkeypatch)
    assert fs.run_serial(wire.cfg)["issues"] == ["OPERATOR_REQUIRED"]
    assert wire.run(scenario="NO_ZERO")["issues"] == ["SERIAL_SCENARIO"]
    assert not wire.opened
    assert wire.run(on_step=lambda _m: False)["issues"] == ["OPERATOR_CANCELLED"]
    assert all(p.closed for p in wire.opened)


def test_H02_reject_buffered_frames(monkeypatch):
    wire = Driver(monkeypatch)
    wire.tick_ns = 0
    assert wire.run()["issues"] == ["TIMING"]


def test_H02_release_on_partial_open(monkeypatch):
    wire = Driver(monkeypatch)

    def fail(**kwargs):
        if wire.opened:
            raise PermissionError("PRIVATE-SCALE")
        return wire.open(**kwargs)

    monkeypatch.setattr(fs, "_driver", lambda: (fail, lambda: wire.ids))
    r = wire.run()
    assert r["issues"] == ["SERIAL_IO"] and len(wire.opened) == 1
    assert wire.opened[0].closed and "PRIVATE" not in json.dumps(r)


@pytest.mark.parametrize(
    "raw,issue",
    [
        (b"ST,GS,-  2.280kg", "INVALID_FRAME"),
        (b"ST,GS,+  2.280lb", "INVALID_FRAME"),
        (b"ST,NT,+  2.280kg", "HARDWARE_TARE"),
        (b"OL,GS,+  2.280kg", "OVERLOAD"),
        (b"ST,GS,+ 30.001kg", "OVERLOAD"),
        (b"ST,GS,+0.0000001kg", "INVALID_FRAME"),
        (b"ST,GS,+1e2g", "INVALID_FRAME"),
    ],
)
def test_H02_ascii_wire_rejects_invalid(raw, issue):
    with pytest.raises(ValueError, match=issue):
        fs._ascii(raw)


@pytest.mark.parametrize(
    ("phase", "count"),
    [
        ("BEFORE", 0),
        ("BEFORE", 2),
        ("LOAD", 0),
        ("LOAD", 9),
        ("LOAD", 10),
        ("LOAD", 12),
        ("AFTER", 0),
        ("AFTER", 2),
    ],
)
def test_H02_truncated_parcel_never_passes(monkeypatch, phase, count):
    chunks = fs._Simulation.chunks

    def shorten(self, step, grams, position, message):
        for i, item in enumerate(chunks(self, step, grams, position, message)):
            if position == "包裹" and step == phase and i >= 2 * count:
                break
            yield item

    monkeypatch.setattr(fs._Simulation, "chunks", shorten)
    result = fs.run_serial()
    assert not result["passed"] and result["failed_step"] == "PARCEL"
    assert result["issues"] == ["SCALE_TIMEOUT"] and not result["parcel"]["passed"]
    assert result["locked_g"] is None


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        ("revoke", "REVOKED"),
        ("gap", "TIMING"),
        ("unit", "UNIT_CHANGED"),
        ("unstable", "UNSTABLE"),
        ("zero", "UNLOADED"),
    ],
)
def test_H02_signal_change_around_lock(monkeypatch, kind, reason):
    chunks = fs._Simulation.chunks

    def corrupt(self, step, grams, position, message):
        for i, (tick, data) in enumerate(chunks(self, step, grams, position, message)):
            if position == "包裹" and step == "LOAD" and i >= 20:
                if kind == "revoke":
                    data = data.replace(b"2.280", b"2.320")
                if kind == "gap":
                    tick += 201 * fs.MS
                if kind == "unit":
                    data = data.replace(b"2.280kg", b"2280g")
                if kind == "unstable":
                    data = data.replace(b"ST,", b"US,")
                if kind == "zero":
                    data = data.replace(b"2.280", b"0.000")
            yield tick, data

    monkeypatch.setattr(fs._Simulation, "chunks", corrupt)
    result = fs.run_serial()
    assert not result["passed"] and result["issues"] == [reason] and result["locked_g"] is None


@pytest.mark.parametrize(
    ("second", "reason"),
    [
        (frame(None, "0"), "SEQUENCE"),
        (frame(1, "0"), "SEQUENCE"),
        (frame(3, "0"), "SEQUENCE"),
        (frame(2, "0", mode="T"), "HARDWARE_TARE"),
    ],
)
def test_H02_bridge_replay_out_of_order(second, reason):
    with pytest.raises(ValueError, match=reason):
        list(fs._readings(fs.CRC, [(0, frame(1, "0")), (100 * fs.MS, second)]))


def test_H02_real_io_partial_unplug(monkeypatch):
    wire = Driver(monkeypatch)
    read = Port.read

    def unplug(self, n):
        if self.seq == 12:
            raise OSError("PRIVATE-DISCONNECT")
        return read(self, n)

    monkeypatch.setattr(Port, "read", unplug)
    result = wire.run()
    assert not result["passed"] and result["issues"] == ["SERIAL_IO"]
    assert all(p.closed for p in wire.opened) and "PRIVATE" not in json.dumps(result)


def _virtual_worker(pipe, config):
    with pytest.MonkeyPatch.context() as m:
        Driver(m)
        fs._worker(pipe, config)


def _stalled_worker(pipe, config):
    # Never sends a reply, just like a stalled native open call.
    pipe.poll(20)


def _dead_worker(pipe, config):
    pipe.close()


def test_H02_guard_isolated_callbacks(monkeypatch):
    guarded = fs._watchdog
    monkeypatch.setattr(fs, "_watchdog", lambda *args: guarded(*args, target=_virtual_worker))
    calls: list = []
    r = fs.run_serial(profile(), on_step=calls.append, on_scan=calls.append)
    assert r["passed"] and len(calls) == 23
    assert type(calls[19]) is int and calls[19] > 10**12
    assert r["parcel"]["scan_to_lock_ms"] == 1450
    assert fs.list_devices()[0]["serial"] == "PRIVATE-SCANNER"


@pytest.mark.parametrize(
    ("target", "timeout", "issue"),
    [(_stalled_worker, 0.3, "SERIAL_TIMEOUT"), (_dead_worker, 12, "SERIAL_IO")],
)
def test_H02_guard_native_errors(monkeypatch, target, timeout, issue):
    guarded = fs._watchdog
    monkeypatch.setattr(fs, "_watchdog", lambda *args: guarded(*args, target=target, timeout=timeout))
    r = fs.run_serial(profile(), on_step=lambda msg: True)
    assert not r["passed"] and r["issues"] == [issue]
    assert not r["simulated"] and r["failed_step"] == "DRIVER"


@pytest.mark.parametrize(
    "tamper",
    [
        lambda r: r["trace"].clear(),
        lambda r: r["trace"].pop(),
        lambda r: r["trace"].reverse(),
        lambda r: r["trace"][5].update(mono_ms=19),
        lambda r: r["trace"][4].update(mg=11000),
        lambda r: r["trace"][2].update(stable=1),
        lambda r: r.update(error_g=False),
        lambda r: r.update(scan_to_lock_ms=500),
        lambda r: r.update(lock_ms=901),
        lambda r: r.update(locked_g=2281, error_g=1),
    ],
)
def test_H02_report_sample_replay_rejects_changes(tamper):
    row = fs.run_serial()["parcel"]
    tamper(row)
    assert not fs.trace_ok(row, fs.ASCII)

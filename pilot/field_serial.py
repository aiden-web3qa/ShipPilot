"""ST-03 USB VCP bench. Only a local operator can start real reads.

No port paths, raw frames or unrecognised labels are placed in the report.
The two wire formats are selected explicitly, never inferred during weighing.
"""

import json
import multiprocessing
import re
import sys
from contextlib import ExitStack
from decimal import Decimal
from time import monotonic_ns as _ns

from edge.devices.scanner import Scanner
from edge.scale.parser import Reading, frame, parse
from edge.scale.window import CFG, Window
from pilot.devices import LIMIT_G
from pilot.ports import REFERENCES, STEP_MS
from pilot.rig_io import DEADLINE_MS, HALF_MS, MAX_BYTES, MAX_CHUNKS

ASCII = "ST-GS-ASCII-1"
CRC = "BRIDGE-CRC32-1"
ROLES = ("scanner", "scale")
SCENARIOS = (
    "NORMAL",
    "SCAN_DISCONNECT",
    "SCALE_DISCONNECT",
    "SCALE_DRIFT",
    "WRONG_DEVICE",
    "WRONG_BARCODE",
    "OVERLOAD",
    "NO_ZERO",
    "BAD_CRC",
)
TRACKING = "OUT-0081"
PARCEL_G = 2280
MS = 1_000_000
COM = re.compile(r"COM[1-9][0-9]{0,2}")
SERIAL = re.compile(r"[a-zA-Z0-9._+-]{1,96}")


class _Abort(ValueError):
    """Only internal constant reason codes may reach the published result."""


def _valid(vid, pid, serial):
    return (
        type(vid) is int
        and 0 < vid <= 65535
        and type(pid) is int
        and 0 <= pid <= 65535
        and isinstance(serial, str)
        and SERIAL.fullmatch(serial)
    )


def validate_config(config):
    if (
        not isinstance(config, dict)
        or config.keys() != {"protocol", *ROLES}
        or config["protocol"] not in (ASCII, CRC)
    ):
        raise _Abort("SERIAL_CONFIG")
    for key in ROLES:
        row = config[key]
        if (
            not isinstance(row, dict)
            or row.keys() != {"vid", "pid", "serial"}
            or not _valid(**row)
            or row["serial"].startswith("REPLACE-")
        ):
            raise _Abort("SERIAL_CONFIG")
    if config["scanner"]["serial"] == config["scale"]["serial"]:
        raise _Abort("SERIAL_CONFIG")


def _driver():
    if sys.platform != "win32":
        raise _Abort("SERIAL_PLATFORM")
    try:
        from serial import Serial
        from serial.tools.list_ports import comports
    except ImportError as exc:
        raise _Abort("SERIAL_DRIVER") from exc
    return Serial, comports


def _enumerate(comports):
    try:
        start = _ns()
        devices = list(comports())
        if _ns() - start > DEADLINE_MS * MS:
            raise _Abort("SERIAL_TIMEOUT")
        return [
            dict(vid=p.vid, pid=p.pid, serial=p.serial_number, port=p.device)
            for p in devices
            if _valid(p.vid, p.pid, p.serial_number)
        ]
    except _Abort:
        raise
    except (AttributeError, OSError, ValueError, TypeError):
        raise _Abort("SERIAL_IO") from None


def _local_devices():
    _, comports = _driver()
    return [d for d in _enumerate(comports) if isinstance(d["port"], str) and COM.fullmatch(d["port"])]


def _binding(config, comports):
    devices = _enumerate(comports)
    names = {}
    for kind in ROLES:
        matches = [d["port"] for d in devices if all(d[k] == v for k, v in config[kind].items())]
        if len(matches) != 1 or not isinstance(matches[0], str) or not COM.fullmatch(matches[0]):
            raise _Abort("WRONG_DEVICE")
        names[kind] = matches[0]
    if names["scanner"] == names["scale"]:
        raise _Abort("WRONG_DEVICE")
    return names


def _prompt(callback, text):
    try:
        ok = callback(text)
    except Exception:
        raise _Abort("OPERATOR_CANCELLED") from None
    if ok is False:
        raise _Abort("OPERATOR_CANCELLED")


class _USB:
    def __init__(self, config, on_step, stack):
        self.config = config
        self.on_step = on_step
        open_port, self.comports = _driver()
        self.names = _binding(config, self.comports)
        self.handles = {}
        for role in ROLES:
            # pySerial's Windows backend opens COM ports with no sharing.
            # Keep both handles until final identity check or failed attempt.
            start = _ns()
            device = open_port(
                port=self.names[role],
                baudrate=9600,
                parity="N",
                bytesize=8,
                stopbits=1,
                timeout=0.02,
                write_timeout=0.02,
            )
            stack.callback(device.close)
            if _ns() - start > DEADLINE_MS * MS:
                raise _Abort("SERIAL_TIMEOUT")
            self.handles[role] = device
            self.check()

    def check(self):
        if _binding(self.config, self.comports) != self.names:
            raise _Abort("WRONG_DEVICE")

    def chunks(self, phase, grams, position, message):
        scan = phase == "SCAN"
        role = "scanner" if scan else "scale"
        device = self.handles[role]
        _prompt(self.on_step, message)
        self.check()
        device.reset_input_buffer()
        start = _ns()
        deadline = start + DEADLINE_MS * MS
        count = total = 0
        while _ns() < deadline:
            # Empty reads are finite polls. All bytes of a burst share one
            # receive time so buffering cannot invent a stable sample window.
            # The continuous stream can deliver one byte per driver event.
            # A bounded coalescing read avoids exhausting the chunk limit
            # on a valid 10 Hz scale; the scanner keeps last-byte timing.
            data = device.read(min(192, max(1, device.in_waiting)) if scan else 64)
            tick = _ns()
            if tick > deadline:
                break
            if data:
                count += 1
                total += len(data)
                if count > MAX_CHUNKS or total > MAX_BYTES:
                    raise _Abort("SERIAL_LIMIT")
            yield tick, data


class _Simulation:
    """Same framing, parser, lock and validation as the USB path."""

    def __init__(self, scenario):
        self.scenario = scenario
        self.check()

    def check(self):
        if self.scenario == "WRONG_DEVICE":
            raise _Abort("WRONG_DEVICE")

    def chunks(self, phase, grams, position, message):
        fault = self.scenario
        now = _ns()
        if phase == "SCAN":
            code = "OTHER" if fault == "WRONG_BARCODE" else TRACKING
            data = code.encode("ascii") + b"\r\n"
            yield now, data[:4]
            if fault == "SCAN_DISCONNECT":
                raise _Abort("SCAN_DISCONNECT")
            tick = _ns()
            self.virtual_ns = tick + (HALF_MS + 1) * MS
            yield tick, data[4:]
            yield self.virtual_ns, b""
            return
        if position == "包裹":
            now = self.virtual_ns + STEP_MS * MS
        inject = grams == 2280 and position == "偏载"
        load = phase == "LOAD"
        weight = (grams + 5 if inject and fault == "SCALE_DRIFT" else grams) if load else 0
        if inject and phase == "AFTER" and fault == "NO_ZERO":
            weight = 1
        for idx in range(24):
            tick = now + idx * STEP_MS * MS
            if inject and load and idx == 6 and fault == "SCALE_DISCONNECT":
                raise _Abort("SCALE_DISCONNECT")
            if fault == "BAD_CRC":
                data = frame(idx, str(weight))
                if inject and load and idx == 4:
                    data = data[:-10] + b"XXXXXXXX\r\n"
            elif inject and load and idx == 5 and fault == "OVERLOAD":
                data = b"OL,GS,+  0.000kg\r\n"
            else:
                data = f"ST,GS,+  {weight // 1000}.{weight % 1000:03}kg\r\n".encode("ascii")
            yield tick, data[:4]
            if position == "包裹":
                self.virtual_ns = tick + 5 * MS
            yield tick + 5 * MS, data[4:]


def _scan(source, on_scan):
    gun = Scanner()
    start = received = None
    for tick, data in source.chunks("SCAN", 0, "", "按回车后请在 5 秒内扫描测试标签 OUT-0081。"):
        if received is not None:
            if data:
                raise _Abort("MULTIPLE_SCANS")
            if tick - received >= HALF_MS * MS:
                return received
            continue
        if start is not None and tick - start > HALF_MS * MS:
            raise _Abort("PARTIAL_TIMEOUT")
        if not data:
            continue
        if start is None:
            start = tick
        try:
            labels = gun.feed(data)
        except ValueError:
            raise _Abort("INVALID_BARCODE") from None
        if labels:
            if len(labels) > 1 or gun.buffer:
                raise _Abort("MULTIPLE_SCANS")
            if labels[0] != TRACKING:
                raise _Abort("WRONG_BARCODE")
            received = tick
            if on_scan is not None:
                try:
                    ok = on_scan(received)
                except Exception:
                    raise _Abort("SCAN_CALLBACK") from None
                if ok is False:
                    raise _Abort("SCAN_CALLBACK")
    raise _Abort("SCAN_TIMEOUT")


def _ascii(raw):
    """Stable gross ASCII, no sequence or checksum fields in this profile."""
    if raw.startswith(b"OL,"):
        raise _Abort("OVERLOAD")
    if raw[3:6] == b"NT,":
        raise _Abort("HARDWARE_TARE")
    matched = re.fullmatch(rb"(ST|US),GS,\+ *([0-9]{1,7}(?:\.[0-9]{1,6})?) *(g|kg)", raw)
    if not matched:
        raise _Abort("INVALID_FRAME")
    flag, value, unit = matched.groups()
    mass = Decimal(value.decode("ascii")) * (1000 if unit == b"g" else 1000000)
    if mass > 30_000_000:
        raise _Abort("OVERLOAD")
    if int(mass) != mass:
        raise _Abort("INVALID_FRAME")
    return Reading("", mg=int(mass), stable=flag == b"ST"), unit


def _decode(protocol, raw):
    if protocol == ASCII:
        return _ascii(raw)
    reading = parse(raw)
    if reading.error:
        raise _Abort(reading.error)
    if reading.seq is None:
        raise _Abort("SEQUENCE")
    return reading, raw.partition(b"*")[0].rsplit(b",", 1)[-1]


def _readings(protocol, chunks):
    partial = previous = last_seq = None
    buf = b""
    fresh = True
    for tick, data in chunks:
        if partial is not None and tick - partial > HALF_MS * MS:
            raise _Abort("PARTIAL_TIMEOUT")
        if not data:
            continue
        buf += data
        if b"\r\n" not in buf:
            if len(buf) > 97:
                raise _Abort("SERIAL_LIMIT")
            if partial is None:
                partial = tick
            continue
        raw, buf = buf.split(b"\r\n", 1)
        partial = tick if buf else None
        if b"\r\n" in buf:
            raise _Abort("TIMING")
        if len(raw) > 96 or len(buf) > 97:
            raise _Abort("SERIAL_LIMIT")
        # reset_input_buffer may bisect the ongoing stream. Discard one
        # incomplete leading tail only, never join it to the next frame.
        prefix = (b"ST,", b"US,", b"OL,") if protocol == ASCII else (b"$",)
        if fresh and not raw.startswith(prefix):
            fresh = False
            continue
        fresh = False
        reading, unit = _decode(protocol, raw)
        if previous is not None and not STEP_MS * MS // 2 <= tick - previous <= CFG["max_gap_ms"] * MS:
            raise _Abort("TIMING")
        if last_seq is not None and reading.seq != last_seq + 1:
            raise _Abort("SEQUENCE")
        previous = tick
        last_seq = reading.seq
        yield tick, reading, unit
    raise _Abort("SCALE_TIMEOUT")


def _measure(source, protocol, row, scan_ns=None):
    grams, position = row["reference_g"], row["position"]
    window = Window()
    unit = None
    target = f"{grams} 克参考件放在秤面{position}" if position != "包裹" else "2280 克测试包裹放在秤面中心"
    for phase, message in (
        ("BEFORE", "请确认秤面为空、已回零，再按回车。"),
        ("LOAD", f"请将{target}，待读数稳定后按回车。"),
        ("AFTER", "请移除物品，待秤面回零后按回车。"),
    ):
        begin = None
        streak = 0
        if phase == "LOAD":
            window.reset(zero=row["zero_before"])
        for tick, reading, current in _readings(protocol, source.chunks(phase, grams, position, message)):
            if unit is not None and current != unit:
                raise _Abort("UNIT_CHANGED")
            unit = current
            if begin is None:
                begin = tick
            ms = (tick - begin) // MS
            row["trace"].append(
                dict(
                    phase=phase,
                    mono_ms=ms,
                    mg=reading.mg,
                    stable=reading.stable,
                    unit=unit.decode("ascii"),
                    seq=reading.seq,
                )
            )
            if reading.stable is not True:
                raise _Abort("UNSTABLE")
            if phase != "LOAD":
                if reading.mg != 0:
                    raise _Abort("NO_ZERO")
                streak += 1
                if streak == 3:
                    row["zero_" + phase.lower()] = True
                    break
                continue
            if reading.mg == 0:
                raise _Abort("UNLOADED")
            state = window.push(reading, ms)
            if state == "LOCK" and window.lock is not None:
                row["locked_g"] = window.lock // 1000
                row["error_g"] = row["locked_g"] - grams
                row["lock_ms"] = ms
                if scan_ns is not None:
                    row["scan_to_lock_ms"] = (tick - scan_ns) // MS
                if abs(row["error_g"]) > LIMIT_G:
                    raise _Abort("SCALE_DRIFT")
            elif state == "REVOKE":
                raise _Abort("REVOKED")
            elif row["locked_g"] is not None:
                if abs(reading.mg - row["locked_g"] * 1000) > CFG["revoke_over_g"] * 1000:
                    streak = 0
                else:
                    streak += 1
                    if streak == CFG["revoke_count"]:
                        break
        if phase == "LOAD" and (row["locked_g"] is None or streak < CFG["revoke_count"]):
            raise _Abort("SCALE_TIMEOUT")
        if phase != "LOAD" and not row["zero_" + phase.lower()]:
            raise _Abort("NO_ZERO")
    row["passed"] = True


def _row(reference_g, position):
    return dict(
        reference_g=reference_g,
        position=position,
        zero_before=False,
        zero_after=False,
        passed=False,
        locked_g=None,
        error_g=None,
        lock_ms=None,
        trace=[],
    )


class _Trace:
    """Replay decoded measurements, without claiming to verify the original wire bytes."""

    def __init__(self, trace, protocol):
        self.trace = trace
        self.protocol = protocol

    def chunks(self, phase, grams, position, message):
        for sample in self.trace:
            if sample["phase"] != phase:
                continue
            tick, mg, unit = sample["mono_ms"], sample["mg"], sample["unit"]
            seq = sample["seq"]
            if (
                type(tick) is not int
                or not 0 <= tick <= DEADLINE_MS
                or type(mg) is not int
                or not 0 <= mg <= 30_000_000
                or sample["stable"] is not True
                or unit not in ("kg", "g")
            ):
                raise _Abort("BAD_TRACE")
            amount = Decimal(mg) / (1_000_000 if unit == "kg" else 1000)
            if self.protocol == ASCII:
                if seq is not None:
                    raise _Abort("BAD_TRACE")
                data = f"ST,GS,+{amount:f}{unit}\r\n".encode("ascii")
            else:
                if type(seq) is not int or not 0 <= seq < 10**10:
                    raise _Abort("BAD_TRACE")
                data = frame(seq, f"{amount:f}", unit)
            yield tick * MS, data


def trace_ok(row, protocol):
    """Recompute the first lock, post-lock samples and both zeros on report verification."""
    try:
        if (
            protocol not in (ASCII, CRC)
            or not isinstance(row["trace"], list)
            or not 1 <= len(row["trace"]) <= MAX_CHUNKS + 6
            or any(type(row[k]) is not int for k in ("reference_g", "lock_ms", "locked_g", "error_g"))
            or any(row[k] is not True for k in ("passed", "zero_before", "zero_after"))
        ):
            return False
        actual = _row(row["reference_g"], row["position"])
        _measure(_Trace(row["trace"], protocol), protocol, actual)
        if row["position"] == "包裹":
            duration = row["scan_to_lock_ms"]
            if type(duration) is not int or duration < HALF_MS + actual["lock_ms"]:
                return False
            actual["scan_to_lock_ms"] = duration
        return actual == row
    except (KeyError, ValueError, TypeError, AttributeError):
        return False


def _initial(simulated):
    return dict(
        simulated=simulated,
        production_open=False,
        field_signed=False,
        passed=False,
        issues=[],
        failed_step="BIND",
        protocol=None,
        tracking=None,
        locked_g=None,
        calibration=[],
        parcel=None,
    )


def _attempt(config, scenario, on_step, on_scan):
    simulated = config is None
    result: dict = _initial(simulated)
    try:
        with ExitStack() as stack:
            if scenario not in SCENARIOS or (not simulated and scenario != "NORMAL"):
                raise _Abort("SERIAL_SCENARIO")
            source: _USB | _Simulation
            if simulated:
                result["protocol"] = CRC if scenario == "BAD_CRC" else ASCII
                source = _Simulation(scenario)
            else:
                validate_config(config)
                if not callable(on_step):
                    raise _Abort("OPERATOR_REQUIRED")
                result["protocol"] = config["protocol"]
                source = _USB(config, on_step, stack)
            for grams in REFERENCES:
                for index, position in enumerate(("中心", "偏载")):
                    result["failed_step"] = f"CALIBRATE-{grams}-{index}"
                    row = _row(grams, position)
                    result["calibration"].append(row)
                    _measure(source, result["protocol"], row)
            result["failed_step"] = "SCAN"
            scan_ns = _scan(source, on_scan)
            result["tracking"] = TRACKING
            result["failed_step"] = "PARCEL"
            result["parcel"] = _row(PARCEL_G, "包裹")
            _measure(source, result["protocol"], result["parcel"], scan_ns)
            result["failed_step"] = "FINAL_CHECK"
            source.check()
        result.update(passed=True, failed_step=None, locked_g=result["parcel"]["locked_g"])
    except _Abort as exc:
        result["issues"].append(str(exc))
    except (OSError, ValueError, TypeError, AttributeError):
        result["issues"].append("SERIAL_IO")
    return result


def _worker(pipe, config):
    """Keep native calls in this child, including inventory and final close."""

    def send(kind, value):
        pipe.send_bytes(json.dumps([kind, value], ensure_ascii=True, allow_nan=False).encode("ascii"))

    def ask(kind, value):
        send(kind, value)
        return pipe.recv_bytes(1) == b"1"

    with pipe:
        try:
            if config is None:
                result = _local_devices()
            else:
                result = _attempt(
                    config, "NORMAL", lambda msg: ask("STEP", msg), lambda ns: ask("SCAN", ns)
                )
        except _Abort as exc:
            send("ERROR", str(exc))
        except Exception:
            send("ERROR", "SERIAL_IO")
        else:
            send("RESULT", result)


def _exchange(pipe, on_step, on_scan, timeout):
    # Equipment I/O stays bounded even when a driver ignores read timeouts.
    # Waiting for the local operator is deliberately outside the guard.
    while pipe.poll(timeout):
        kind, value = json.loads(pipe.recv_bytes(256 * 1024))
        if kind == "RESULT":
            return value
        if kind == "ERROR":
            raise _Abort(value)
        if kind not in ("STEP", "SCAN"):
            raise _Abort("SERIAL_IO")
        callback = on_step if kind == "STEP" else on_scan
        try:
            accepted = callback is None or callback(value) is not False
        except Exception:
            accepted = False
        pipe.send_bytes(b"1" if accepted else b"0")
    raise _Abort("SERIAL_TIMEOUT")


def _watchdog(config, on_step, on_scan, *, target=_worker, timeout=12):
    # Spawn with an independent module state; local callbacks remain in the
    # parent's process. No user-selected code, shell or device IDs in argv.
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=target, args=(child, config), daemon=True)
    with parent, child:
        proc.start()
        child.close()
        try:
            result = _exchange(parent, on_step, on_scan, timeout)
            proc.join(2)
            if proc.exitcode is None:
                raise _Abort("SERIAL_TIMEOUT")
            if proc.exitcode != 0:
                raise _Abort("SERIAL_IO")
            return result
        finally:
            if proc.is_alive():
                proc.kill()
                proc.join(2)
            if not proc.is_alive():
                proc.close()


def list_devices():
    """For explicit local inventory only. No port is opened here."""
    try:
        return _watchdog(None, None, None)
    except _Abort:
        raise
    except (EOFError, OSError, ValueError, RuntimeError, AssertionError):
        raise _Abort("SERIAL_IO") from None


def run_serial(config=None, scenario="NORMAL", on_step=None, on_scan=None):
    """One independent ST-03 attempt. No transparent retry or simulation fallback."""
    if config is None:
        return _attempt(None, scenario, None, on_scan)
    failed: dict = _initial(False)
    try:
        validate_config(config)
        if scenario != "NORMAL":
            raise _Abort("SERIAL_SCENARIO")
        if not callable(on_step):
            raise _Abort("OPERATOR_REQUIRED")
        failed["failed_step"] = "DRIVER"
        return _watchdog(config, on_step, on_scan)
    except _Abort as exc:
        failed["issues"].append(str(exc))
    except (EOFError, OSError, ValueError, RuntimeError, AssertionError):
        failed["issues"].append("SERIAL_IO")
    return failed

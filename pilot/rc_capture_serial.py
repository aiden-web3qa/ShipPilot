"""RC-02 scanner policy and the existing USB/scale drivers. Never substitute a shipment label."""

import json
from contextlib import ExitStack

from edge.devices.scanner import Scanner
from pilot import field_serial as wire
from pilot.ports import REFERENCES

TRACKING = "IN-9016"
GROSS = 2280
SCENARIOS = (*wire.SCENARIOS, "MULTIPLE_SCANS", "PARCEL_DISCONNECT", "PARCEL_DRIFT")


class _Sim(wire._Simulation):
    def chunks(self, phase, grams, position, message):
        if phase == "SCAN":
            code = b"OUT-0081" if self.scenario == "WRONG_BARCODE" else TRACKING.encode("ascii")
            if self.scenario == "MULTIPLE_SCANS":
                code += b"\r\n" + code
            yield wire._ns(), code[:3]
            if self.scenario == "SCAN_DISCONNECT":
                raise wire._Abort("SCAN_DISCONNECT")
            tick = wire._ns()
            self.virtual_ns = tick + (wire.HALF_MS + 1) * wire.MS
            yield tick, code[3:] + b"\r\n"
            yield self.virtual_ns, b""
            return
        if position == "包裹" and phase == "LOAD":
            if self.scenario == "PARCEL_DISCONNECT":
                raise wire._Abort("SCALE_DISCONNECT")
            if self.scenario == "PARCEL_DRIFT":
                grams += 5
        yield from super().chunks(phase, grams, position, message)


def scan(source, trigger):
    gun = Scanner()
    start = received = None
    message = f"按回车清空扫码缓存，随后 5 秒内扫描退货测试标签 {TRACKING}。扫码成功立即启动双路录像。"
    for tick, data in source.chunks("SCAN", 0, "", message):
        if received is not None:
            if data:
                raise wire._Abort("MULTIPLE_SCANS")
            if tick - received >= wire.HALF_MS * wire.MS:
                return received
            continue
        if start is not None and tick - start > wire.HALF_MS * wire.MS:
            raise wire._Abort("PARTIAL_TIMEOUT")
        if not data:
            continue
        if start is None:
            start = tick
        try:
            labels = gun.feed(data)
        except ValueError:
            raise wire._Abort("INVALID_BARCODE") from None
        if labels:
            if len(labels) != 1 or gun.buffer:
                raise wire._Abort("MULTIPLE_SCANS")
            if labels[0] != TRACKING:
                raise wire._Abort("WRONG_BARCODE")
            received = tick
            if not trigger(received):
                raise wire._Abort("SCAN_CALLBACK")
    raise wire._Abort("SCAN_TIMEOUT")


def _attempt(config, fault, prompt, trigger):
    data = wire._initial(config is None)
    try:
        with ExitStack() as stack:
            driver: _Sim | wire._USB
            if config is None:
                data["protocol"] = wire.CRC if fault == "BAD_CRC" else wire.ASCII
                driver = _Sim(fault)
            else:
                wire.validate_config(config)
                data["protocol"] = config["protocol"]
                driver = wire._USB(config, prompt, stack)
            for grams in REFERENCES:
                for i, pos in enumerate(("中心", "偏载")):
                    data["failed_step"] = f"CALIBRATE-{grams}-{i}"
                    row = wire._row(grams, pos)
                    data["calibration"].append(row)
                    wire._measure(driver, data["protocol"], row)
            data["failed_step"] = "SCAN"
            tick = scan(driver, trigger)
            data.update(tracking=TRACKING, failed_step="PARCEL", parcel=wire._row(GROSS, "包裹"))
            wire._measure(driver, data["protocol"], data["parcel"], tick)
            data["failed_step"] = "FINAL_CHECK"
            driver.check()
        data.update(passed=True, failed_step=None, locked_g=data["parcel"]["locked_g"])
    except wire._Abort as exc:
        data["issues"].append(str(exc))
    except (OSError, ValueError, TypeError, AttributeError):
        data["issues"].append("SERIAL_IO")
    return data


def _worker(pipe, config):
    def send(kind, value):
        pipe.send_bytes(json.dumps([kind, value], ensure_ascii=True, allow_nan=False).encode("ascii"))

    def ask(kind, value):
        send(kind, value)
        return pipe.recv_bytes(1) == b"1"

    with pipe:
        try:
            # Import and worker startup can take seconds. Check the parent
            # still permits I/O immediately before opening the two ports.
            if not ask("STEP", None):
                send("ERROR", "OPERATOR_CANCELLED")
                return
            result = _attempt(config, "NORMAL", lambda msg: ask("STEP", msg), lambda ns: ask("SCAN", ns))
        except Exception:
            send("ERROR", "SERIAL_IO")
        else:
            send("RESULT", result)


def run(config, fault, prompt, trigger):
    if fault not in SCENARIOS or (config is not None and fault != "NORMAL"):
        raise ValueError("SERIAL_SCENARIO")
    if config is None:
        return _attempt(None, fault, None, trigger)
    if not callable(prompt):
        raise ValueError("OPERATOR_REQUIRED")
    wire.validate_config(config)
    # Parent owns the camera trigger. The child can only send fixed step prompts,
    # the monotonic scan instant, a sanitized result, or an error code.
    result = wire._initial(False)
    try:
        return wire._watchdog(config, lambda text: prompt(text) is True, trigger, target=_worker)
    except wire._Abort as exc:
        result["issues"].append(str(exc))
    except (EOFError, OSError, RuntimeError, ValueError, AssertionError):
        result["issues"].append("SERIAL_IO")
    return result

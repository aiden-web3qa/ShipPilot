"""SIM-SCALE-1, no assumptions about physical device protocols."""

import re
from dataclasses import dataclass
from decimal import Decimal
from zlib import crc32


@dataclass(frozen=True)
class Reading:
    raw: str
    seq: int | None = None
    mg: int | None = None
    stable: bool | None = None
    error: str | None = None


def frame(seq, value, unit="g", mode="S"):
    n = "-" if seq is None else str(seq)
    data = b"$" + f"{n},{mode},{value},{unit}".encode("ascii")
    return data + b"*" + f"{crc32(data):08X}".encode() + b"\r\n"


def parse(raw):
    h = (raw + b"\r\n").hex()
    try:
        data, checksum = raw.rsplit(b"*", 1)
        if checksum != f"{crc32(data):08X}".encode():
            return Reading(h, error="CRC")
        n, state, val, unit = data.decode("ascii").split(",")
        if not re.fullmatch(r"\$(?:[0-9]{1,10}|-)", n):
            raise ValueError
        if state in ("T", "OL"):
            return Reading(h, error="OVERLOAD" if state == "OL" else "HARDWARE_TARE")
        if (
            state not in ("S", "U", "?")
            or unit not in ("g", "kg")
            or not re.fullmatch(r"[+]?\d{1,7}(?:[.]\d{1,6})?", val)
        ):
            raise ValueError
        mass = Decimal(val) * (1000 if unit == "g" else 1000000)
        if mass > 30000000 or mass != int(mass):
            raise ValueError
        return Reading(
            h, None if n == "$-" else int(n[1:]), int(mass), {"S": True, "U": False, "?": None}[state]
        )
    except (ArithmeticError, ValueError, UnicodeError):
        return Reading(h, error="INVALID_FRAME")


class Parser:
    def __init__(self):
        self.buffer = b""

    def reset(self):
        self.buffer = b""

    def feed(self, chunk):
        self.buffer += chunk
        result = []
        while b"\r\n" in self.buffer:
            raw, self.buffer = self.buffer.split(b"\r\n", 1)
            result.append(parse(raw) if len(raw) <= 96 else Reading(raw[:96].hex(), error="OVERFLOW"))
        if len(self.buffer) > 96:
            result.append(Reading(self.buffer[:96].hex(), error="OVERFLOW"))
            self.reset()
        return result

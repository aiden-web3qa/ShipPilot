"""Bounded simulation inputs. The HTTP surface never accepts ports, paths or raw device data."""

from dataclasses import dataclass
from typing import Protocol

from PIL import Image, ImageDraw

from edge.devices.control import CONFIG
from edge.media.capture import image
from edge.scale.parser import frame
from edge.scale.window import CFG

PACKAGES = ("普通箱", "冰袋箱", "改包装")
LIGHTS = ("早间", "晚间")
REFERENCES = (500, 2280, 4800)
VIEWS = ("top", "side")
FRAMES = 13
STEP_MS = 1000 // CFG["frequency_hz"]
ROLES = (*VIEWS, "scanner", "scale")


@dataclass(frozen=True)
class Device:
    serial: str
    kind: str
    port: str


@dataclass(frozen=True)
class Chunk:
    at_ms: int
    data: bytes | None  # None marks a cable disconnect. Never join two connection epochs.


@dataclass(frozen=True)
class Scene:
    station: str
    index: int

    @property
    def package(self):
        return PACKAGES[self.index // 2]

    @property
    def light(self):
        return LIGHTS[self.index % 2]

    @property
    def label(self):
        return ("A", "B")[self.index % 2]

    @property
    def code(self):
        return f"SIM-{self.station}-{self.index:02d}"

    def marker(self, view):
        # Bits encode station, case and camera even on frames sharing the same red or blue overlay.
        return 0x80 | (0x20 if self.station == "RC-02" else 0) | self.index << 1 | int(view == "side")


class Source(Protocol):
    """Caller supplies the transport. Inputs must be finite, already read with a transport deadline."""

    def enumerate(self) -> tuple[Device, ...]: ...
    def scan(self, device: Device, case: Scene) -> tuple[Chunk, ...]: ...
    def weigh(self, device: Device, grams: int, offset: bool) -> tuple[Chunk, ...]: ...
    def picture(self, device: Device, case: Scene, n: int) -> Image.Image | None: ...


def kind(role):
    return "camera" if role in VIEWS else role


class Simulation:
    def __init__(self, station, scenario):
        self.station = station
        self.fault = scenario
        self.bindings = CONFIG["stations"][station]

    def enumerate(self):
        found = [Device(self.bindings[role], kind(role), f"SIM-P{n}") for n, role in enumerate(ROLES)]
        if self.fault == "PORT_SWAP":
            found[0], found[1] = (
                Device(found[1].serial, "camera", "SIM-P0"),
                Device(found[0].serial, "camera", "SIM-P1"),
            )
        if self.fault == "WRONG_DEVICE":
            other = "ST-03" if self.station == "RC-02" else "RC-02"
            found[0] = Device(CONFIG["stations"][other]["top"], "camera", "SIM-P0")
        return tuple(found)

    def scan(self, device, case):
        if device.serial != self.bindings["scanner"]:
            raise ValueError("SCANNER_ID")
        data = case.code.encode("ascii") + b"\r\n"
        mid = 6
        if self.fault == "SCAN_SPLIT":
            return Chunk(0, data[:mid]), Chunk(5, None), Chunk(12, data[mid:])
        return Chunk(0, data[:mid]), Chunk(7, data[mid:-1]), Chunk(9, data[-1:])

    def weigh(self, device, grams, offset):
        if device.serial != self.bindings["scale"]:
            raise ValueError("SCALE_ID")
        chunks = []
        error = 5 if self.fault == "SCALE_DRIFT" and grams == 2280 and offset else 0
        # Two zero checks, one before placement and one after removal.
        input_g = [0] + [grams + error + e for e in (0, 1, -1, 0, 0, 1, 0, -1, 0, 0)] + [0]
        for i, g in enumerate(input_g):
            tick = i * STEP_MS
            if self.fault == "SCALE_DISCONNECT" and grams == 2280 and offset and i == 6:
                chunks.append(Chunk(tick - 30, None))
            msg = frame(i, f"{g // 1000}.{g % 1000:03}", "kg") if i % 2 else frame(i, str(g))
            chunks.extend([Chunk(tick + 1, msg[:5]), Chunk(tick + 2, msg[5:])])
        return tuple(chunks)

    def picture(self, device, case, n):
        view = next((v for v in VIEWS if self.bindings[v] == device.serial), None)
        if not view:
            raise ValueError("CAMERA_ID")
        if self.fault == "CAMERA_GAP" and case.index == 2 and view == "top" and 4 <= n < 7:
            return None
        if self.fault == "FOREIGN_FRAME" and case.index == 1 and view == "top" and n == 0:
            case = Scene(case.station, 0)
        im = image(case.label, view, n, case.code[-2:])
        draw = ImageDraw.Draw(im)
        # These small synthetic fixtures test only visibility and provenance, never real OCR.
        background = ("#cf9b5c", "#b9d7da", "#a89482")[case.index // 2]
        if case.light == "晚间":
            background = ("#775a38", "#638688", "#645548")[case.index // 2]
        draw.rectangle((16, 44, 304, 159), fill=background)
        draw.text((35, 60), case.code, fill="white")
        draw.text((35, 82), ("PLAIN", "ICE", "REBOX")[case.index // 2], fill="white")
        draw.text((35, 107), ("AM", "PM")[case.index % 2] + "   " + str(n), fill="white")
        # A distinct white/black strip marks the seal region. Re-check it after encoding.
        paint = 235 if case.light == "早间" else 178
        for k in range(8):
            v = paint if case.marker(view) & (1 << k) else 8
            draw.rectangle((185 + k * 12, 87, 196 + k * 12, 109), fill=(v, v, v))
        if self.fault == "OCCLUDED" and case.index == 3 and view == "side":
            draw.rectangle((164, 74, 288, 125), fill="#655347")
        return im

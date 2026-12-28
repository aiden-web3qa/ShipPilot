import re


def validate_code(value):
    if not re.fullmatch(r"[A-Za-z0-9._:+/=-]{1,128}", value):
        raise ValueError("INVALID_BARCODE")
    return value


class Scanner:
    def __init__(self):
        self.buffer = b""

    def disconnect(self):
        self.buffer = b""

    def feed(self, data):
        self.buffer += data
        out = []
        while b"\r\n" in self.buffer:
            raw, self.buffer = self.buffer.split(b"\r\n", 1)
            out.append(validate_code(raw.decode("ascii")))
        if len(self.buffer) > 129:
            self.disconnect()
            raise ValueError("BARCODE_TOO_LONG")
        return out

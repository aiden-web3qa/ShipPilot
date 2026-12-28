import hashlib
import json
from datetime import UTC, datetime

import rfc8785
from jsonschema import Draft202012Validator, FormatChecker

from core.db import ROOT


def digest(v):
    return hashlib.sha256(rfc8785.dumps(v)).hexdigest()


def utc(t):
    return t.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def now():
    return datetime.now(UTC)


class Problem(Exception):
    def __init__(self, status, code, field=None, version=None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.field = field
        self.version = version


def require(ok, status, code, field=None):
    if not ok:
        raise Problem(status, code, field)


def unique_fields(pairs):
    d = {}
    for k, v in pairs:
        require(k not in d, 422, "DUPLICATE_KEY")
        d[k] = v
    return d


def decode(buf):
    try:
        val = json.loads(buf, object_pairs_hook=unique_fields)
        rfc8785.dumps(val)
        return val
    except (ValueError, UnicodeError, RecursionError, OverflowError) as e:
        raise Problem(422, "INVALID_JSON") from e


SPECS = [
    json.loads((ROOT / "contracts" / f).read_text("utf8"))
    for f in ("core.json", "station.json", "extension.json")
]
MODELS = {
    name: Draft202012Validator(
        {"components": doc["components"], "$ref": "#/components/schemas/" + name},
        format_checker=FormatChecker(),
    )
    for doc in reversed(SPECS)
    for name in doc["components"]["schemas"]
}


def validate(name, data):
    exc = next(MODELS[name].iter_errors(data), None)
    if exc:
        raise Problem(422, "INVALID_FIELD", ".".join(map(str, exc.path)) or "body")
    if isinstance(data, dict) and any(
        isinstance(v, str) and (not v.strip() or len(v) > 256 or "\x00" in v) for v in data.values()
    ):
        raise Problem(422, "INVALID_TEXT")

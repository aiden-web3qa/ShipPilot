import re
from decimal import Decimal

from core.common import require

FIELDS = ("packaging_g", "ice_g", "other_tare_g")


def mg(v):
    if v is None:
        return None
    require(re.fullmatch(r"(0|[1-9][0-9]{0,4})([.][0-9]{1,3})?", str(v)), 422, "WEIGHT_PRECISION")
    n = int(Decimal(str(v)) * 1000)
    require(n <= 30000000, 422, "OVER_RANGE")
    return n


def grams(v):
    return None if v is None else v / 1000


def net(gross, box, ice, other, *, confirmed_empty=False):
    items = (box, ice, other)
    if gross is None:
        return None
    n = gross - sum(x for x in items if x is not None)
    require(n >= 0, 422, "NEGATIVE_NET", "net_weight_g")
    if None in items:
        return None
    require(n or confirmed_empty, 422, "CHECK_EMPTY_CARTON", "net_weight_g")
    return n


def facts(values, refs):
    out = {}
    for k in FIELDS:
        val = mg(values[k])
        if val:
            require(k in refs and refs[k]["mg"] == val, 422, "MEASUREMENT_REQUIRED", k)
            out[k] = dict(refs[k], source="MEASURED")
        else:
            out[k] = dict(mg=val, source="UNKNOWN" if val is None else "NOT_PLACED")
    return out

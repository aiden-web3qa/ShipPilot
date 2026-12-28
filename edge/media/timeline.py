"""One PTS origin per segment. Never extrapolate across a reconnect."""

from datetime import datetime, timedelta
from fractions import Fraction

from core.common import require, utc


def clock(camera, start, pts=0, num=1, den=90000, error=100):
    require(num > 0 and den > 0 and start >= 0 and error >= 0, 422, "BAD_CLOCK")
    return dict(
        camera_id=camera,
        first_pts=pts,
        time_base_num=num,
        time_base_den=den,
        first_mono_ms=start,
        uncertainty_ms=error,
    )


def at(c, pts):
    return c["first_mono_ms"] + round(
        Fraction((pts - c["first_pts"]) * 1000 * c["time_base_num"], c["time_base_den"])
    )


def wall(meta, t):
    return utc(datetime.fromisoformat(meta["recorded_at"]) + timedelta(milliseconds=t - meta["t0"]))


class Timeline:
    def __init__(self, session):
        self.session = session
        self.rows = []

    def add(self, t, state, grams=None):
        require(not self.rows or t >= self.rows[-1][0], 409, "TIMELINE_RESET")
        self.rows.append((t, state, grams))

    def value(self, session, t):
        if session == self.session:
            for ms, state, v in reversed(self.rows):
                if ms <= t:
                    return state, v
        return "WAIT", None

    @classmethod
    def read(cls, c, sid):
        import json

        obj = cls(sid)
        for r in c.execute(
            "select tick_ms,kind,body_json from event_log where session_id=? and kind in ('READING','WEIGHT','INVALIDATED','DISCONNECTED') order by tick_ms,seq",
            (sid,),
        ):
            d = json.loads(r["body_json"])
            if r["kind"] == "WEIGHT":
                obj.add(r[0], "LOCK", d["gross_mg"] / 1000)
            elif r["kind"] == "READING":
                obj.add(r[0], "DYNAMIC", d["g"])
            elif d.get("reason") == "disconnect" or r["kind"] == "DISCONNECTED":
                obj.add(r[0], "LOST")
            else:
                obj.add(r[0], "WAIT")
        return obj

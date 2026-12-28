"""A separate spend ledger survives business snapshot rollbacks. No request bodies or secrets."""

import sqlite3
from contextlib import closing, contextmanager
from datetime import timedelta, timezone

from core.common import now, require, utc

ZONE = timezone(timedelta(hours=8))
MAX_TOKENS = 2_000_000


def parts(data):
    """Only bill a breakdown that includes all tokens, including reasoning."""
    if not isinstance(data, dict):
        return None, None, None
    prompt, reply, total = (data.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens"))
    if type(total) is not int or not 1 <= total < MAX_TOKENS:
        return None, None, None
    if not all(type(x) is int and 0 <= x <= total for x in (prompt, reply)) or prompt + reply != total:
        return None, None, total
    return prompt, reply, total


def prices(config):
    # Prices in millionths of a currency unit per million tokens.
    if config is None:
        return (None, None, None, None, None)
    keys = {"currency", "in_rate", "out_rate", "month_limit", "reserve"}
    if (
        type(config) is not dict
        or set(config) != keys
        or config["currency"] not in ("CNY", "USD")
        or not all(type(config[k]) is int and 0 < config[k] <= 10**12 for k in keys - {"currency"})
        or config["reserve"] > config["month_limit"]
    ):
        raise ValueError("INVALID_TARIFF")
    return tuple(config[k] for k in ("currency", "in_rate", "out_rate", "month_limit", "reserve"))


class Ledger:
    def __init__(self, folder, tariff=None, *, recover=True):
        self.currency, self.in_rate, self.out_rate, self.cap, self.reserve = prices(tariff)
        self.path = folder / "usage.sqlite3"
        with self.connection() as db:
            db.execute("""create table if not exists calls(
              id text primary key,stamp text not null,day text not null,state text not null,
              currency text, in_rate integer,out_rate integer,hold integer,
              input integer,output integer,total integer,fee integer)""")
            db.execute("create index if not exists by_day on calls(day)")
            if db.execute(
                "select 1 from calls where currency is not null and currency is not ? limit 1",
                (self.currency,),
            ).fetchone():
                raise ValueError("CURRENCY_CHANGED")
            # An independent quality run may overlap a live business request.
            if recover:
                db.execute("update calls set state='INTERRUPTED' where state='SENDING' and id not like 'qa:%'")
            db.execute("""create table if not exists quality_runs(
                run text primary key, started text not null, plan text not null, prompt text not null,
                model text not null, effort text not null, batches integer not null,
                completed integer not null default 0)""")
            db.execute("""create table if not exists quality_results(
                run text not null, batch integer not null, payload text not null,
                primary key(run,batch))""")

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.execute("pragma synchronous=FULL")
            db.execute("begin immediate")
            yield db

    def read(self, db, stamp):
        day = stamp.astimezone(ZONE).date().isoformat()
        month = day[:7]
        row = db.execute(
            """select count(*),coalesce(sum(day=?),0),coalesce(sum(total),0),
            coalesce(sum(fee),0),coalesce(sum(max(hold,0)),0),coalesce(sum(fee is null),0),
            coalesce(sum(state='SENDING'),0),coalesce(sum(state not in ('OK','SENDING')),0),
            coalesce(sum(input),0),coalesce(sum(output),0),
            coalesce(sum(hold<0),0),coalesce(sum(currency is null),0), coalesce(sum(id like 'qa:%'),0)
            from calls where day>=? and day<=?""",
            (day, month + "-01", month + "-31"),
        ).fetchone()
        calls, today, tokens, fee, held, unknown, pending, errors, n_in, n_out, overspent, unpriced, checks = row
        used = fee + held
        stop = self.cap is not None and (used + self.reserve > self.cap or unpriced > 0 or overspent > 0)
        return dict(
            day=day,
            calls=calls,
            quality_calls=checks,
            today=today,
            tokens=tokens,
            in_tokens=n_in,
            out_tokens=n_out,
            estimated=fee if self.currency else None,
            held=held if self.currency else None,
            unknown=unknown,
            pending=pending,
            failures=errors,
            currency=self.currency,
            month_limit=self.cap,
            blocked=bool(stop),
            warning=bool(stop or (self.cap and used * 5 >= self.cap * 4)),
        )

    def summary(self):
        with self.connection() as db:
            return self.read(db, now())

    def book(self, job, limit):
        with self.connection() as db:
            stamp = now()
            totals = self.read(db, stamp)
            require(totals["today"] < limit, 429, "AI_BUDGET")
            require(not totals["blocked"], 429, "AI_COST")
            require(not db.execute("select 1 from calls where id=?", (job,)).fetchone(), 409, "AI_CONFLICT")
            db.execute(
                """insert into calls(id,stamp,day,state,currency,in_rate,out_rate,hold)
                values(?,?,?,'SENDING',?,?,?,?)""",
                (job, utc(stamp), totals["day"], self.currency, self.in_rate, self.out_rate, self.reserve),
            )

    def finish(self, job, usage, success):
        n_in, n_out, total = parts(usage)
        with self.connection() as db:
            row = db.execute(
                "select in_rate,out_rate,hold from calls where id=? and state='SENDING'", (job,)
            ).fetchone()
            if not row:
                return
            fee = None
            hold = row[2]
            if n_in is not None and row[0] is not None:
                fee = (n_in * row[0] + n_out * row[1] + 999999) // 1000000
                # A higher-than-planned actual charge halts new calls until reviewed.
                hold = 0 if fee <= row[2] else -1
            db.execute(
                """update calls set state=?,input=?,output=?,total=?,fee=?,hold=? where id=?""",
                ("OK" if success else "FAILED", n_in, n_out, total, fee, hold, job),
            )

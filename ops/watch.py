"""Read-only independent disk and queue sampler. It cannot prove a network outage."""

import argparse
import csv
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from time import monotonic, sleep

from core.common import now, utc

STATIONS = ("ST-03", "RC-02")
FIELDS = (
    "sample_utc",
    "elapsed_s",
    "free_bytes",
    "sealed",
    "backlog",
    "oldest_pending_utc",
    "pending_bytes",
    "verified_bytes",
)
STATION_FIELDS = (*FIELDS, "station")


def observe(db, output, single=False, station=None):
    if station is not None and station not in STATIONS:
        raise ValueError("STATION")
    suffix = (station,) if station else ()
    scope = (
        """ join local_session s on s.tenant=m.tenant and s.evidence_id=m.evidence_id
            where s.tenant='DEMO' and s.station=?"""
        if station
        else ""
    )
    start = 0.0
    least = None
    gap = last = 0.0
    count = 0
    with Path(output).open("x", encoding="utf-8-sig", newline="") as dest:
        out = csv.writer(dest)
        out.writerow(STATION_FIELDS if station else FIELDS)
        while True:
            with closing(
                sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
            ) as c:
                c.execute("begin")
                # Count manifests independently of the number of assets in each.
                n, waiting, oldest = c.execute(
                    """select count(*),count(*) filter(where t.state is not 'VERIFIED'),
                        min(m.sealed_utc) filter(where t.state is not 'VERIFIED')
                        from sealed_manifest m left join transfer t using(tenant,evidence_id)"""
                    + scope,
                    suffix,
                ).fetchone()
                pending, signed = c.execute(
                    """select sum(a.file_size) filter(where t.state is not 'VERIFIED'),
                        sum(a.file_size) filter(where t.state='VERIFIED')
                        from sealed_manifest m join local_asset a using(tenant,evidence_id)
                        left join transfer t using(tenant,evidence_id)"""
                    + scope,
                    suffix,
                ).fetchone()
            free = shutil.disk_usage(Path(db).parent).free
            sampled = monotonic()
            if count == 0:
                start = sampled
            elapsed = sampled - start
            least = free if least is None else min(free, least)
            gap = max(gap, elapsed - last)
            last = elapsed
            count += 1
            out.writerow(
                [
                    utc(now()),
                    round(elapsed, 3),
                    free,
                    n,
                    waiting,
                    oldest,
                    pending or 0,
                    signed or 0,
                    *suffix,
                ]
            )
            dest.flush()
            if single or elapsed >= 86400:
                break
            sleep(min(60, 86400 - elapsed))
    return dict(
        elapsed_s=round(last, 3),
        samples=count,
        max_gap_s=round(gap, 3),
        min_free=least,
        continuous_24h=not single and last >= 86400 and gap <= 90,
        network_verified=False,
        **({"tenant": "DEMO", "station": station} if station else {}),
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("database", type=Path)
    cli.add_argument("csv", type=Path)
    cli.add_argument("--single", action="store_true")
    cli.add_argument("--station", choices=STATIONS, help="Scope queue totals to one DEMO station")
    args = cli.parse_args()
    print(json.dumps(observe(args.database, args.csv, args.single, args.station)))

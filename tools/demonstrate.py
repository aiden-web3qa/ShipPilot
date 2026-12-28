"""Create a sanitized acceptance record in a fresh, ephemeral lab."""

import json
import sqlite3
import tempfile
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg

from core.audit import audit_rows, validate_chain
from edge.pilot import walkthrough
from lab.cluster import temporary
from lab.replay import Tape, verify
from lab.runtime import laboratory
from lab.server import serve
from worker.anchor import run_pending


def record(env, client):
    report = {"mode": "lab", "walkthrough": walkthrough()}

    def expect_failure(fn):
        try:
            fn()
        except ValueError as exc:
            return str(exc)
        raise RuntimeError("negative test unexpectedly passed")

    tape = Tape()
    damaged = deepcopy(tape.steps)
    damaged[6]["response"]["receipt"]["body"]["objects"][0]["bytes"] += 1
    report["negative_cases"] = {
        "modified_bytes": expect_failure(lambda: verify(damaged)),
        "other_key": expect_failure(lambda: verify(tape.steps, b"0" * 32)),
    }
    with psycopg.connect(env.owner) as c:
        report["database"] = {
            "version": c.execute("show server_version").fetchall()[0][0],
            "sqlite": sqlite3.sqlite_version,
            "rls_tables": c.execute(
                "select count(*) from pg_tables where schemaname='ship_p1' and rowsecurity"
            ).fetchall()[0][0],
        }

    def post(path, actor, data, device=None, idem=None):
        r = client.post(path, json=data, headers=env.headers(actor, idem or str(uuid4()), device))
        r.raise_for_status()
        return r.json()

    packet = post("/v1/shifts", "picker", env.shift_body(), "ST-03")
    report["signed_ticket_body"] = packet["body"]
    order = tape.steps[0]["body"]
    key = str(uuid4())
    results = [
        post("/v1/orders/events", "adapter", order, idem=token)["status"] for token in (key, key, None)
    ]
    with psycopg.connect(env.dsns["api"]) as c:
        c.execute("set local app.tenant_id='DEMO'")
        report["orders"] = {
            "attempts": results,
            "rows": c.execute("""select order_id,package_id,package_line_id,qty,reserved,consumed
        from ship_p1.parcel_line where order_id='O-2601'""").fetchall(),
        }
    anchor = run_pending(env.dsns, "DEMO", env.vault, env.anchor_sign)
    lookup = {"scan_value": "OUT-0081", "carrier": "TEST", "purpose": "SHIPMENT", "shop_id": "SHOP-A"}
    report["lookup"] = post("/v1/parcels/lookup", "picker", lookup)
    rows = audit_rows(env.dsns["inspector"], "DEMO")

    def check(items):
        return validate_chain(items, anchor, env.anchor_sign.public_key(), "DEMO")

    report["before_second_anchor"] = check(rows)
    report["negative_cases"]["lost_tail"] = expect_failure(lambda: check(rows[:-2]))
    changed = deepcopy(rows)
    changed[1]["actor_id"] = "edited"
    report["negative_cases"]["modified_actor"] = expect_failure(lambda: check(changed))
    report["final_anchor"] = run_pending(env.dsns, "DEMO", env.vault, env.anchor_sign)["body"]
    if (
        results != ["APPLIED", "APPLIED", "DUPLICATE"]
        or report["before_second_anchor"]["unchecked_tail"] != 1
    ):
        raise RuntimeError("unexpected replay")
    return report


def main():
    dest = Path("artifacts")
    dest.mkdir(exist_ok=True)
    with (
        tempfile.TemporaryDirectory() as path,
        temporary() as owner,
        laboratory(owner, Path(path)) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False) as client,
    ):
        data = record(env, client)
    (dest / "walkthrough.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf8"
    )
    print(data["database"], data["orders"], data["negative_cases"])


if __name__ == "__main__":
    main()

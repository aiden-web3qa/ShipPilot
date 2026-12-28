"""Exercise a fresh lab. Write only synthetic data, never credentials or a database."""

import argparse
import csv
import json
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from core.db import isolated
from core.weight import check
from edge.runtime import load, transaction
from edge.scale.parser import Parser, frame
from edge.scale.service import TRACE, payload
from edge.scale.window import Window
from lab.cluster import temporary
from lab.runtime import laboratory
from lab.server import serve
from tests.test_returns import balance, change, create, submit
from tests.test_service import key, order, push
from tests.test_station import command, packet, read, send, wait


def ensure(ok, message):
    if not ok:
        raise RuntimeError(message)


def main(target: Path):
    target.mkdir(exist_ok=True, parents=True)

    def save(name, x):
        (target / name).write_text(
            json.dumps(x, ensure_ascii=False, indent=2, default=str), encoding="utf8"
        )

    def table(name, rows):
        with (target / name).open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)

    with (
        tempfile.TemporaryDirectory() as tmp,
        temporary() as postgres,
        laboratory(postgres, Path(tmp)) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=20) as h,
    ):
        a = create("last-item", h, env)
        b = dict(a, return_id="R-competing", external_return_no="X-2", event_id=key())
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda body: submit(h, env, body), [a, b]))
        codes = [r.status_code for r in results]
        ensure(sorted(codes) == [201, 409], "last item race")
        winner = (a, b)[codes.index(201)]
        entry: dict = {
            "status_codes": codes,
            "winner": winner["return_id"],
            "balance_qty_reserved_consumed": [balance(env, winner)],
        }
        event_id = key()
        for _ in range(2):
            change(h, env, winner, "CANCEL", event=event_id).raise_for_status()
            entry["balance_qty_reserved_consumed"].append(balance(env, winner))
        with isolated(env.dsns["api"], "DEMO", "ship_api") as c:
            entry["mismatches"] = c.execute(Path("db/pg/reconcile.sql").read_text("utf8")).fetchall()
        ensure(not entry["mismatches"], "quota reconciliation")
        save("returns.json", entry)
        sv = env.supervisor
        diagnostics = [sv.check("ST-03", fault) for fault in ["swap", "ambiguous", "disk", "main", None]]
        save("station.json", diagnostics)
        ensure(push(h, env, order("run", tracking="AA-081")).is_success, "order import")
        b = packet(h, env)
        sid = send(h, env, b).json()["session_id"]
        wait(h, env, sid)
        sv.replay(sid, "standard")
        vals = []
        for n, ice in enumerate([300, None, 0]):
            resp = command(
                h,
                env,
                sid,
                "SET_TARE",
                packaging_g=180,
                ice_g=ice,
                other_tare_g=0,
                tare_record_id="T" + str(n + 1),
            )
            resp.raise_for_status()
            with transaction(env.edge) as c:
                row, d = load(c, sid)
                body = payload(c, row, d)
                vals.append(
                    {"ice_g": ice, "server": check(body), "version": d["weight"], "facts": d["fields"]}
                )
            if n == 0:
                r = h.post(
                    "/v1/weights/check",
                    json=dict(body, net_weight_g=1500),
                    headers=env.headers("picker", key()),
                )
                ensure(r.status_code == 422, "incorrect net rejected")
                save("rejected-weight.json", r.json())
        ensure([v["server"]["net_g"] for v in vals] == [1800, None, 2100], "tare revisions")
        save("revisions.json", vals)
        command(h, env, sid, "SEAL", weight_version=4, seal_ref="S-001").raise_for_status()
        sv.replay(sid, "unload")
        ensure(read(h, env, sid)["state"] == "SEALED", "local sealing")
        with transaction(env.edge) as c:
            events = [
                dict(seq=r["seq"], kind=r["kind"], tick_ms=r["tick_ms"], body=json.loads(r["body_json"]))
                for r in c.execute("select * from event_log where session_id=? order by seq", (sid,))
            ]
            save("events.json", events)
            table(
                "samples.csv",
                [
                    dict(x)
                    for x in c.execute(
                        """select r.frame_no,r.raw_hex,r.purpose,r.outcome,s.seq,s.window_epoch,s.mono_ms,s.ts_ms,s.weight_mg,s.stable from raw_scale r left join sample s on r.tenant=s.tenant and r.session_id=s.session_id and r.sample_seq=s.seq where r.session_id=? order by r.frame_no""",
                        (sid,),
                    )
                ],
            )
        ensure(
            any(e["kind"] == "FIRST_FRAME" and 0 <= e["body"]["delay_ms"] <= 1000 for e in events),
            "first frame timing",
        )
        print("PASS trace", codes, [v["server"]["net_g"] for v in vals], len(events), "events")
    w = Window()
    p = Parser()
    trace = []
    for k, v in enumerate([0] + TRACE + [2300] * 3):
        raw = frame(k, v)
        action = w.push(p.feed(raw)[0], k * 100)
        trace.append(
            {
                "seq": k,
                "raw_hex": raw.hex(),
                "g": v,
                "mono_ms": k * 100,
                "event": action,
                "locked_mg": w.lock,
            }
        )
    ensure(trace[13]["event"] == "LOCK" and trace[16]["event"] == "REVOKE", "drift and revocation")
    table("lock.csv", trace)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dest", type=Path, default=Path("artifacts/trace"))
    main(parser.parse_args().dest)

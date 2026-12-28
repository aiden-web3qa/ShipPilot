"""Supplementary acceptance on an isolated pilot lab. Run with the product venv."""

import json
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from time import monotonic, sleep

PRODUCT = Path.cwd()
HOME = PRODUCT / "artifacts" / "extra-check"
HOME.mkdir(exist_ok=True, parents=True)
sys.path.insert(0, str(PRODUCT))
os.chdir(PRODUCT)
sys.dont_write_bytecode = True
for k in (
    "P2_REDIS_URL",
    "CELERY_BROKER_URL",
    "CELERY_BROKER_READ_URL",
    "CELERY_BROKER_WRITE_URL",
    "CELERY_CONFIG_MODULE",
    "CELERY_RESULT_BACKEND",
):
    os.environ.pop(k, None)
import httpx

from lab.cluster import temporary
from lab.runtime import laboratory
from lab.server import serve
from phase3.runtime import running
from pilot.verify_report import verify
from tests.test_pipeline import seed
from tests.test_service import key
from tests.test_station import command, packet, read, send, station, wait

ST = "ST-03"
RC = "RC-02"
out = HOME / "flow.json"
steps = []


def result(title, actual, want):
    ok = actual == want
    steps.append(dict(case=title, actual=actual, expected=want, ok=ok))
    out.write_text(
        json.dumps(
            dict(
                simulated=True,
                passed=sum(1 for r in steps if r["ok"]),
                failed=sum(1 for r in steps if not r["ok"]),
                checks=steps,
            ),
            indent=2,
        ),
        "utf-8",
    )
    print("PASS" if ok else "FAIL", title, actual, flush=True)


def check(env, h):
    lab = {"X-Lab-Key": env.session}

    def current(site=ST):
        r = h.get("/pilot/state", params={"station": site}, headers=env.headers("lead"))
        r.raise_for_status()
        return r.json()

    def action(act, site=ST, who="lead", rev=None, token=None, **data):
        rev = rev if rev is not None else current(site)["revision"]
        return h.post(
            "/pilot/actions",
            json=dict(action=act, station=site, revision=rev, **data),
            headers=env.headers(who, token or key()),
        )

    def ok(*a, **kw):
        r = action(*a, **kw)
        r.raise_for_status()
        return r.json()

    def switch(enable):
        gate = next(v for v in h.get("/lab/ops", headers=lab).json()["gates"] if v["shop_id"] == "SHOP-A")
        r = h.post(
            "/lab/gates",
            headers=lab,
            json=dict(shop="SHOP-A", version=gate["revision"], reason="本机验收", enable=enable),
        )
        r.raise_for_status()

    def arm(limit):
        ok("ARM", limit=limit)
        assert ok("CHECK", group="all", scenario="NORMAL")["eligible"]
        ok("REQUEST")
        return ok("APPROVE", who="both")

    seed(env, h)
    auth = h.get("/lab/state", headers=lab).json()["auth"]
    result("preflight_GET_unauthenticated", h.get("/pilot/state", params={"station": ST}).status_code, 401)
    for who, status in (
        ("reviewer", 403),
        ("reviewerB", 403),
        ("lead", 200),
        ("both", 200),
        ("inspector", 403),
        ("appeal", 403),
    ):
        got = [
            h.get("/pilot/" + path, params={"station": ST}, headers=auth[who]).status_code
            for path in ("state", "report")
        ]
        result("role_" + who, got, [status, status])
    result("read_trial_wrong_shop", action("VIEW", who="reviewerB", participant=1).status_code, 404)
    result("trial_lead_not_reviewer", action("VIEW", participant=1).status_code, 403)
    result("bad_site", action("ARM", site="ST-04", rev=0, limit=1).status_code, 422)
    result("no_change_from_denied_operations", current()["revision"], 0)
    # Race a stop with all checks running. No test-specific hooks are substituted.
    a = ok("ARM", limit=2)
    with ThreadPoolExecutor(2) as pool:
        work = pool.submit(action, "CHECK", group="all", scenario="NORMAL")
        deadline = monotonic() + 6
        while current()["revision"] == a["revision"] and monotonic() < deadline:
            sleep(0.015)
        stopped = ok("STOP", batch=a["batch"], rev=a["revision"])
        stale = work.result()
        result(
            "stop_during_real_preflight",
            [stopped["mode"], stale.status_code, current()["mode"], len(current()["checks"])],
            ["STOPPED", 409, "STOPPED", 0],
        )
    limited = arm(2)
    b = packet(h, env)
    switch(False)
    result("shop_pause_denies_arm", action("ARM", site=RC, limit=1).status_code, 503)
    result("shop_pause_allows_supervisor_stop", action("STOP", batch=limited["batch"]).status_code, 200)
    result("stop_with_shop_paused_changes_state", current()["mode"], "STOPPED")
    attempt = send(h, env, b)
    result("cannot_open_after_shop_pause_and_stop", attempt.status_code, 409)
    if attempt.status_code == 202:
        sid = attempt.json()["session_id"]
        wait(h, env, sid)
        command(h, env, sid, "ABORT", reason="test").raise_for_status()
    switch(True)
    result("restoring_shop_does_not_restore_batch", current()["mode"], "STOPPED")
    ok("STOP")
    limited = arm(2)
    b = packet(h, env)
    ready = Barrier(2, timeout=10)

    def paired(duplicate):
        ready.wait()
        return send(h, env, b)

    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(paired, [1, 2]))
    result("same_scan_concurrent_retries", [r.status_code for r in replies], [202, 202])
    result(
        "same_scan_replayed_once", replies[0].json() == replies[1].json() and current()["used"] == 1, True
    )
    sid = replies[0].json()["session_id"]
    wait(h, env, sid)
    waiting = dict(
        b,
        command_id=key(),
        station_version=station(h, env)["station_version"],
        scan_value="B-001",
        local_ticket_id="B-1",
    )
    queued = send(h, env, waiting).json()
    result(
        "waiting_ticket_does_not_consume_quota", [queued.get("outcome"), current()["used"]], ["WAITING", 1]
    )
    halted = ok("STOP", batch=limited["batch"], rev=limited["revision"])
    result("stale_stop_with_same_batch_while_recording", [halted["mode"], halted["used"]], ["STOPPED", 1])
    env.supervisor.replay(sid, "standard")
    command(
        h, env, sid, "SET_TARE", packaging_g=180, ice_g=300, other_tare_g=0, tare_record_id="test5"
    ).raise_for_status()
    command(
        h, env, sid, "SEAL", weight_version=read(h, env, sid)["weight_version"], seal_ref="S-03"
    ).raise_for_status()
    env.supervisor.replay(sid, "unload")
    result("active_shipment_seals_after_stop", wait(h, env, sid, "SEALED")["net_g"], 1800)
    accept = dict(
        station_version=station(h, env)["station_version"],
        command_id=key(),
        confirmed_ticket="B-1",
        shift_ticket_id=b["shift_ticket_id"],
    )
    path = "/edge/v1/scans/" + queued["scan_id"] + "/accept"
    trial = send(h, env, accept, path)
    result(
        "cannot_start_waiting_ticket_after_stop",
        [trial.status_code, trial.json().get("code")],
        [409, "PILOT_CLOSED"],
    )
    result("waiting_preserved_after_stop", queued["scan_id"] in station(h, env)["pending_scan_ids"], True)
    result(
        "failed_accept_no_station_increment", station(h, env)["station_version"], accept["station_version"]
    )
    result("other_station_unchanged", current(RC)["mode"], "TRAINING")
    doc = h.get("/pilot/report", params={"station": ST}, headers=env.headers("lead")).json()
    result("export_after_faults", verify(doc, doc["fingerprint"]) == doc["sha256"], True)
    result("no_external_actions", doc["report"]["production_open"], False)
    result(
        "export_no_raw_codes",
        all(item not in json.dumps(doc) for item in ["AA-081", "B-001", "OUT-0081"]),
        True,
    )


with (
    tempfile.TemporaryDirectory(dir=HOME) as folder,
    temporary() as owner,
    laboratory(owner, Path(folder), pilot=True) as env,
    serve(env.app) as url,
    running(env),
    httpx.Client(base_url=url, trust_env=False, timeout=40) as h,
):
    check(env, h)
result("clean_shutdown", [env.assist.failures, env.stamp_errors, env.shadow_errors], [0, 0, 0])
raise SystemExit(int(any(not step["ok"] for step in steps)))

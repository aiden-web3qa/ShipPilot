"""Soak the simulated installation across three actual process-lifecycle contexts."""

import json
import os
import time
from pathlib import Path
from threading import enumerate as live_threads

from phase3.runtime import running
from pilot.persist_check import crosscheck
from pilot.persist_service import Repository, locked
from tests.continuity_flow import create
from tests.fault_flow import STATE, STATUS, act
from tests.identity_floor import get, post
from tests.identity_gateway import login, new_client
from tests.storage_service import NEW, capture, order, users
from tests.storage_service import STATE as BACKUPS

WORKERS = {
    "timeout",
    "dispatch-OCR",
    "dispatch-COMPARE",
    "manual",
    "summary-24h",
    "timeproof",
    "shadow-evaluation",
    "backup",
}


def test_repeated_workspace_sessions_preserve_receipts_and_drain_workers(tmp_path):
    start = time.monotonic()
    rows = []
    baseline = set(live_threads())
    with locked(tmp_path):
        for index, part in enumerate(["queue", "model", "stamp"]):
            tick = time.monotonic()
            repo = Repository(tmp_path, interval=1, keep=2)
            with repo.live() as env, users(env) as (a, b, service, sender), running(env):
                if index == 0:
                    order(service)
                    record = capture(sender, a)
                    eid = record["id"]
                    with create(a, "shift_lead", "SUPERVISOR") as lead:
                        request = post(lead, "/v3/timeproof", dict(action="submit", evidence_id=eid))
                        original = request["request_id"]
                    first = get(a, BACKUPS)["last_auto"]
                else:
                    seen = get(sender, "/lab/archive?station=ST-03")["rows"][0]
                    assert seen["verified"] and seen["receipt"] == record["receipt"]
                with new_client(str(a.base_url).rstrip("/")) as lead:
                    login(lead, "shift_lead", NEW)
                    deadline = time.monotonic() + 45
                    url = "/v3/timeproof?evidence_id=" + eid
                    while (signed := get(lead, url))["state"] == "QUEUED":
                        assert time.monotonic() < deadline
                        time.sleep(0.5)
                    assert signed["request_id"] == original and signed["attempts"] == 1
                    assert signed["state"] == "VERIFIED_SIMULATION" and signed["proof"]["verified"]
                state = get(a, STATE)
                assert not state["isolated"] and state["pending"] is None
                held = act(a, state, "isolate", components=[part])
                assert get(service, STATUS)["isolated"] == [part]
                candidate = act(a, held, "probe", components=[part])
                clear = act(b, candidate, "recover", id=candidate["pending"]["id"])
                assert not clear["isolated"] and clear["revision"] == state["revision"] + 3
                stop = time.monotonic() + (132 if index == 0 else 18)
                samples = 0
                while True:
                    assert get(service, "/workbench/cases")["rows"][0]["return_id"] == "R-01"
                    assert get(a, STATE)["metrics"]["available"]
                    latest = get(a, BACKUPS)
                    samples += 1
                    if samples >= 10 and (
                        index != 0 or (latest["last_auto"] != first and latest["healthy"])
                    ):
                        break
                    assert time.monotonic() < stop, (latest["last_error"], samples)
                    time.sleep(0.5 if index else 2)
                assert latest["healthy"] and len(latest["backups"]) <= 2
                with env.freeze:
                    counts = crosscheck(env)
                assert counts["receipts"] == counts["orders"] == counts["cases"] == 1
            remaining = [t.name for t in live_threads() if t not in baseline and t.name in WORKERS]
            assert not remaining
            assert not (env.stamp_errors or env.shadow_errors or env.assist.failures)
            assert repo.data["clean"] and not repo.data["last_error"]
            assert len(repo.data["backups"]) == 2
            rows.append(
                dict(
                    cycle=index + 1,
                    isolated_and_restored=part,
                    poll_rounds=samples,
                    receipt_count=counts["receipts"],
                    timestamp_attempts=signed["attempts"],
                    backups_retained=len(repo.data["backups"]),
                    seconds=round(time.monotonic() - tick, 3),
                    running_workers=remaining,
                )
            )
    if target := os.getenv("READINESS_REPORT"):
        dest = Path(target)
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "soak.json").write_text(
            json.dumps(
                dict(
                    simulated=True,
                    passed=True,
                    cycles=len(rows),
                    worker_errors=0,
                    elapsed_seconds=round(time.monotonic() - start, 3),
                    backup_interval_minutes=1,
                    automatic_backup_observed=True,
                    same_receipt=True,
                    same_stamp_request=True,
                    sessions=rows,
                ),
                indent=2,
            )
            + "\n",
            "utf8",
        )

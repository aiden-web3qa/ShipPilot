"""Run from the package root in a clean environment. No production profile is used."""

import argparse
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path.cwd()))

from contextlib import ExitStack

from lab.server import serve
from phase3.runtime import running
from pilot.__main__ import workspace
from pilot.persist_check import crosscheck
from pilot.switch_runtime import defaults
from tests.continuity_flow import create
from tests.identity_floor import INITIAL, NEW, SHIP, get, post
from tests.identity_gateway import login, new_client
from tests.storage_service import STATE, action, capture, order, users
from tests.switch_flow import NEXT, act
from tests.switch_flow import STATE as SWITCH


def require(ok, what):
    if not ok:
        raise RuntimeError(what)


def control(admin, current, action, **fields):
    body = dict(action=action, reason="独立安装复核组件隔离与恢复", revision=current["revision"], **fields)
    return post(admin, "/fault/actions", body, 200)


args = argparse.Namespace(
    fault_test=False,
    trial_test=False,
    switch_test=False,
    continuity_test=False,
    storage_test=False,
    identity_test=False,
    engineering=False,
    smoke=False,
    open=True,
)
for name in list(os.environ):
    if name.startswith(("P2_REDIS_", "CELERY_")):
        os.environ.pop(name)
if not __debug__:
    raise RuntimeError("Run without optimization")
with tempfile.TemporaryDirectory(prefix="h09-clean-profile-") as profile:
    folder = Path(profile)
    os.environ["LOCALAPPDATA"] = str(folder / "local")
    os.environ["SHIP_BACKUP_DIR"] = str(folder / "independent")
    os.environ["SHIP_WITNESS_DIR"] = str(folder / "separate-witness")
    for i in (1, 2):
        with workspace(args) as (env, accounts):
            require(
                accounts.path == folder / "local/ShipPilot/accounts.sqlite3",
                "accounts.path == folder / 'local/ShipPilot/accounts.sqlite3'",
            )
            require(accounts.requires_setup() == (i == 1), "accounts.requires_setup() == (i == 1)")
            require(
                env.repo.witness.parent == folder / "separate-witness",
                "env.repo.witness.parent == folder / 'separate-witness'",
            )
            require(
                env.repo.base.parent == folder / "independent",
                "env.repo.base.parent == folder / 'independent'",
            )
            with ExitStack() as stack:
                if i == 1:
                    a, b, h, s = stack.enter_context(users(env))
                    lead = stack.enter_context(create(a, "cleanlead9", "SUPERVISOR"))
                else:
                    url = stack.enter_context(serve(env.app))
                    a = stack.enter_context(new_client(url))
                    b = stack.enter_context(new_client(url))
                    login(b, "secondadmin", NEW)
                    s = stack.enter_context(new_client(url))
                    lead = stack.enter_context(new_client(url))
                    login(lead, "cleanlead9", NEW)
                    login(a, "rootadmin", INITIAL)
                    login(s, "sender1", NEW)
                    s.headers["X-Station"] = SHIP
                stack.enter_context(running(env))
                lead.timeout = 120
                trial = get(lead, "/trial/state")
                if not isinstance(trial, dict) or not trial:
                    raise RuntimeError("missing supervisor trial state")
                print("PASS trial supervisor state after", "restart" if i == 2 else "first launch")
                a.timeout = b.timeout = 120
                fault = get(a, "/fault/state")
                require(fault["isolated"] == ([] if i == 1 else ["graph"]), "unexpected isolation state")
                require(fault["pending"] is None, "unexpected approval request")
                print("PASS fault admin state after", "restart" if i == 2 else "first launch")
                if i == 1:
                    order(h)
                    record = capture(s, a)
                    require(action(a, "backup")["healthy"], "action(a, 'backup')['healthy']")
                    generation = env.repo.data["active"]
                    sw = get(a, SWITCH)
                    require(sw["active"] == defaults(), "sw['active'] == defaults()")
                    req = act(a, sw, "plan", target=NEXT, fault="none")
                    applied = act(b, req, "apply", id=req["pending"]["id"])
                    require(
                        applied["active"] == NEXT and applied["last"]["differences"] == 0,
                        "applied['active'] == NEXT and applied['last']['differences'] == 0",
                    )
                    require(
                        get(s, "/lab/archive?station=" + SHIP)["summary"]["verified"] == 1,
                        "get(s, '/lab/archive?station=' + SHIP)['summary']['verified'] == 1",
                    )
                    fault = control(a, get(a, "/fault/state"), "isolate", components=["graph"])
                    require(fault["isolated"] == ["graph"], "isolate graph before restart")
                    trial_probe = control(a, fault, "probe", components=["graph"])
                    require(trial_probe["pending"] and trial_probe["last"]["ok"], "probe before restart")
                    first_id = trial_probe["pending"]["id"]
                else:
                    state = control(a, fault, "probe", components=["graph"])
                    require(state["pending"] and state["last"]["ok"], "repeat probe after restart")
                    request_id = state["pending"]["id"]
                    require(request_id != first_id, "stale recovery proposal")
                    restored = control(b, state, "recover", id=request_id)
                    require(restored["isolated"] == [] and restored["pending"] is None, "second approval")
                    print(
                        "PASS fault isolation persisted, proposal invalidated, probed again and recovered"
                    )
                    require(env.repo.data["active"] == generation, "env.repo.data['active'] == generation")
                    require(get(a, STATE)["healthy"], "get(a, STATE)['healthy']")
                    require(get(a, SWITCH)["active"] == NEXT, "get(a, SWITCH)['active'] == NEXT")
                    require(
                        get(s, "/lab/archive?station=" + SHIP)["summary"]["verified"] == 1,
                        "get(s, '/lab/archive?station=' + SHIP)['summary']['verified'] == 1",
                    )
                    from pilot.continuity import load as baseline

                    require(
                        any(
                            (
                                len(baseline(env.repo, pt)["receipts"]) == 1
                                for pt in env.repo.data["backups"]
                            )
                        ),
                        "any((len(baseline(env.repo, pt)['receipts']) == 1 for pt in env.repo.data['backups']))",
                    )
                    require(
                        get(s, "/lab/archive?station=" + SHIP)["rows"][0]["receipt"] == record["receipt"],
                        "get(s, '/lab/archive?station=' + SHIP)['rows'][0]['receipt'] == record['receipt']",
                    )
                    with env.freeze:
                        check = crosscheck(env)
                    require(
                        check["orders"]
                        == check["cases"]
                        == check["receipts"]
                        == check["edge"]["verified"]
                        == 1,
                        "check['orders'] == check['cases'] == check['receipts'] == check['edge']['verified'] == 1",
                    )
                require(
                    env.stamp_errors == env.shadow_errors == env.assist.failures == 0,
                    "env.stamp_errors == env.shadow_errors == env.assist.failures == 0",
                )
    print(
        "PASS persistent workspace restart with one signed receipt, case and order, checked separate signed witness and v2 selection"
    )

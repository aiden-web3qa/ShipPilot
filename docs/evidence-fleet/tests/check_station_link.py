"""Run ST-03 and an isolated, normally configured workbench as separate local processes.

Use the project interpreter from the unpacked project. No real port or camera is selected.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]


def check(condition, code):
    if not condition:
        raise RuntimeError(code)


def main(target):
    sys.path.insert(0, str(ROOT))
    from pilot.__main__ import workspace
    from pilot.fleet_link import read_status
    from pilot.persist_service import home_path
    from tests.continuity_flow import create
    from tests.fleet_flow import STATE, get, go
    from tests.storage_service import users

    check(not target.exists() and target.parent.is_dir(), "Choose a new output JSON file")
    with tempfile.TemporaryDirectory(dir=ROOT, prefix=".link-") as folder, patch.dict(os.environ):
        temp = Path(folder)
        feed = temp / "status"
        home = temp / "station"
        for name in list(os.environ):
            if name.startswith(("CELERY_", "P2_REDIS_", "SHIP_")):
                os.environ.pop(name)
        os.environ.update(LOCALAPPDATA=str(temp), SHIP_ST03_FEED=str(feed), PYTHONUTF8="1")
        check(home_path() == temp / "ShipPilot", "A fresh local repository is required")
        cmd = [sys.executable, "-m", "pilot.live", "serve", "--home", str(home), "--feed", str(feed)]
        records = []
        with subprocess.Popen(
            cmd, cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True
        ) as service:

            def send(line):
                service.stdin.write(line + "\n")
                service.stdin.flush()

            def await_feed(wanted, after=0):
                deadline = time.monotonic() + 120
                while time.monotonic() < deadline:
                    packet = read_status(feed)
                    if packet["state"] == wanted and packet["seq"] > after:
                        return packet["seq"]
                    check(service.poll() is None, "Service stopped early")
                    time.sleep(0.25)
                raise RuntimeError("Service timeout " + wanted)

            try:
                await_feed("READY")
                options = SimpleNamespace(storage_test=False, smoke=False, engineering=False)
                with (
                    workspace(options) as (env, _accounts),
                    users(env) as (admin, *_),
                    create(admin, "manager8", "SUPERVISOR") as manager,
                ):
                    check(env.repo.station_feed == feed, "Missing SHIP_ST03_FEED")
                    env.supervisor.simulated_usage = 60

                    def snapshot(expected):
                        board = get(manager, STATE)
                        packet = board["feed"]
                        check(packet["state"] == expected, "Gateway disagrees with service")
                        check(packet["serial_simulated"] and packet["camera_simulated"], "Physical device")
                        check(board["simulated"] and not board["production_open"], "Production")
                        stages = {j["station"]: j["stage"] for j in board["jobs"]}
                        records.append(
                            dict(state=expected, seq=packet["seq"], epoch=packet["epoch"], stages=stages)
                        )
                        print("PASS", records[-1], flush=True)
                        return board

                    await_feed("READY")
                    state = snapshot("READY")
                    for station in ("ST-03", "RC-02"):
                        state = go(manager, state, "assign", station=station, parcel="LINK-" + station)
                        task = next(j for j in state["jobs"] if j["station"] == station)
                        state = go(manager, state, "start", job=task["id"])
                    send("device DISCONNECT")
                    seq = await_feed("OFFLINE", state["feed"]["seq"])
                    snapshot("OFFLINE")
                    expected = {"ST-03": "HOLD", "RC-02": "CAPTURING"}
                    check(records[-1]["stages"] == expected, "Interruption scope")
                    send("device NORMAL")
                    await_feed("READY", seq)
                    board = snapshot("READY")
                    check(records[-1]["stages"] == expected, "Spontaneous resume")
                    check(not board["stations"][0]["ready"], "Review still required")
                    send("stop")
                    check(service.wait(timeout=90) == 0, "Stop failed")
                    snapshot("STOPPED")
                    check(records[-1]["stages"] == expected, "Unexpected cross-station change")
            finally:
                if service.poll() is None:
                    service.stdin.close()
                    try:
                        service.wait(timeout=90)
                    except subprocess.TimeoutExpired:
                        service.terminate()
                        service.wait(timeout=30)
        report = json.loads((home / "summary.json").read_bytes())["report"]
        check(report["attempts"] == 0 and not report["production_open"], "Unexpected physical job")
        check(
            all(y["seq"] > x["seq"] for x, y in zip(records, records[1:], strict=False)),
            "Non-monotonic reports",
        )
        data = dict(simulated=True, production_open=False, attempts=report["attempts"], records=records)
        with target.open("x", encoding="utf8") as output:
            json.dump(data, output, indent=2)
            output.write("\n")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())

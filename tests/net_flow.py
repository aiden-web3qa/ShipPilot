"""A real workbench login, four independent station processes and a restartable TLS hub."""

import json
import os
import time
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import av
import pytest

from pilot import net_hub as hub
from pilot import net_wire as wire
from pilot.__main__ import workspace
from pilot.persist_service import home_path
from tests.continuity_flow import create
from tests.hub_process import local, process
from tests.identity_floor import get, post
from tests.identity_gateway import new_client
from tests.storage_service import users

STATE = "/network/state"
ACTION = "/network/actions"
WHY = "已核对模拟包裹和原工位释放记录"


def wait_for(check):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.25)
    pytest.fail("No matching station state")


def command(board, action, **fields):
    return dict(id=uuid4().hex, revision=board["revision"], action=action, **fields)


def stage(board, parcel):
    return next(j for j in board["jobs"] if j["parcel"] == parcel)


def test_net_four_nodes_authenticated_desk_and_central_restart(tmp_path, monkeypatch):
    center = tmp_path / "hub"
    local(center)
    cfg = SimpleNamespace(storage_test=False, smoke=False, engineering=False)
    for name in list(os.environ):
        if name.startswith(("CELERY_", "P2_REDIS_", "SHIP_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("SHIP_HUB_HOME", str(center))
    assert home_path() == tmp_path / "ShipPilot"
    with (
        workspace(cfg) as (env, _),
        users(env) as (admin, _, service, sender),
        create(admin, "netmanager", "SUPERVISOR") as boss,
        create(admin, "netreview", "SUPERVISOR") as peer,
        ExitStack() as stack,
    ):
        assert get(boss, "/lab/state")["net_enabled"]
        assert "net_enabled" not in get(sender, "/lab/state")
        with new_client(str(admin.base_url).rstrip("/")) as anon:
            assert anon.get(STATE).status_code == 401
        for unprivileged in (admin, sender, service):
            assert unprivileged.get(STATE).status_code == 403
            assert post(unprivileged, ACTION, {}, 403)["code"] == "ACCESS_DENIED"
        assert boss.get(STATE + "?station=ST-03").status_code == 422
        assert boss.get(ACTION).status_code == 422
        assert post(boss, ACTION, {"actor": "netreview"}, 422)["code"] == "FIELDS"

        def read():
            return get(boss, STATE)

        def act(op, **fields):
            return post(boss, ACTION, command(read(), op, **fields))

        def select(station):
            return next(row for row in read()["stations"] if row["station"] == station)

        def leased(send):
            return wait_for(lambda: (send("status").get("job") or {}).get("stage") == "LEASED")

        def finish(send):
            result = send("finish")
            assert not result["error"] and not result["pending"], result
            assert wire.hexkey(result["last_receipt"], 32)
            return result["last_receipt"]

        def launch(station):
            path = tmp_path / station
            bundle = tmp_path / (station + ".json")
            hub.issue(center, station, bundle)
            wire.enroll(path, bundle)
            return stack.enter_context(process("node", path))

        server = ExitStack()
        stack.callback(server.close)
        server.enter_context(process("server", center))
        nodes = {k: launch(k) for k in wire.STATIONS}
        ship, backup, returns, other = nodes.values()
        assert all(s["online"] and s["ready"] for s in read()["stations"])
        start = command(read(), "assign", station="ST-03", parcel="SIM-NET-001")
        first = post(boss, ACTION, start)
        assert not first["replayed"] and post(boss, ACTION, start)["replayed"]
        assert post(peer, ACTION, start, 409)["code"] == "NET_CONFLICT"
        assert post(peer, ACTION, command(first, "assign", station="RC-03", parcel="SIM-NET-001"), 409)
        leased(ship)
        task = stage(read(), "SIM-NET-001")
        assert task["stage"] == "LEASED"
        assert post(
            boss, ACTION, command(read(), "transfer", station="ST-04", job=task["id"], reason=WHY), 409
        )
        assert ship("disconnect")["disconnected"]
        assert ship("start")["pending"] == 1
        assert ship("finish")["pending"] == 2
        # A different workstation stays usable throughout this outage.
        act("assign", station="RC-02", parcel="SIM-RETURN-002")
        leased(returns)
        assert returns("start")["job"]["stage"] == "CAPTURING"
        return_receipt = finish(returns)
        wait_for(lambda: not select("ST-03")["online"])
        assert select("RC-02")["online"]
        alarm = next(a for a in read()["alerts"] if a["station"] == "ST-03" and a["code"] == "OFFLINE")
        act("claim", alert=alarm["id"])
        assert stage(read(), "SIM-NET-001")["stage"] == "LEASED"
        assert post(boss, ACTION, command(read(), "close", alert=alarm["id"], reason=WHY), 409)
        assert not ship("connect")["pending"]
        ship_receipt = ship("status")["last_receipt"]
        assert ship_receipt == stage(read(), "SIM-NET-001")["receipt"]
        act("close", alert=alarm["id"], reason=WHY)
        # Released under the original assignment, granted only to the matching spare.
        transfer = stage(act("assign", station="ST-03", parcel="SIM-TRANSFER-003"), "SIM-TRANSFER-003")
        leased(ship)
        assert not ship("release")["pending"]
        assert stage(read(), transfer["parcel"])["stage"] == "RELEASED"
        assert post(
            boss, ACTION, command(read(), "transfer", job=transfer["id"], station="RC-03", reason=WHY), 409
        )
        act("transfer", job=transfer["id"], station="ST-04", reason=WHY)
        leased(backup)
        assert not backup("start")["error"]
        server.close()
        # Real loss of the TCP listener, including a pending completion.
        offline = backup("finish")
        assert offline["error"] == "NET_OFFLINE" and offline["pending"] == 1, offline
        server.enter_context(process("server", center))
        wait_for(lambda: stage(read(), transfer["parcel"])["stage"] == "DONE")
        wait_for(lambda: backup("status")["pending"] == 0)
        receipts = [ship_receipt, return_receipt, backup("status")["last_receipt"]]
        assert len(set(receipts)) == 3 and all(wire.hexkey(x, 32) for x in receipts)
        final = read()
        assert final["simulated"] and not final["production_open"] and len(final["jobs"]) == 3
        assert all(j["stage"] == "DONE" for j in final["jobs"])
        assert other("status")["job"] is None
        with hub.transaction(center) as c:
            verified = [hub.verify(c, r) for r in receipts]
            assert all(x["verified"] and x["simulated"] for x in verified)
            assert [x["station"] for x in verified] == ["ST-03", "RC-02", "ST-04"]
            assert c.execute("select count(*) from net_upload where op='finish'").fetchone()[0] == 3
        old = wire.identity(tmp_path / "RC-03")
        hub.revoke(center, "RC-03", old["device"])
        wait_for(lambda: other("status")["error"] == "NET_AUTH")
        assert not select("RC-03")["online"]
        assert all("token" not in json.dumps(x) for x in [final, verified])
        if dest := os.environ.get("NETWORK_REPORT"):
            path = Path(dest) / "exchange.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            with hub.transaction(center) as c:
                for record in verified:
                    folder = path.parent / record["station"]
                    hub.media.export(c, record, folder)
                    for view, manifest in record["media"].items():
                        clip = folder / (view + ".mp4")
                        assert clip.stat().st_size == manifest["bytes"]
                        assert sha256(clip.read_bytes()).hexdigest() == manifest["sha256"]
                        with av.open(str(clip), "r", format="mp4") as movie:
                            assert len(list(movie.decode(video=0))) == 30
                            assert record["parcel"] in movie.metadata["title"]
                            assert movie.metadata["title"].endswith(view)
            path.write_text(
                json.dumps(
                    dict(
                        simulated=True,
                        field_signed=False,
                        production_open=False,
                        tls=True,
                        stations=list(nodes),
                        verified=verified,
                        offline_buffered=2,
                        central_restart_pending=1,
                        alarm_closed=any(a["id"] == alarm["id"] and a["closed"] for a in final["alerts"]),
                        jobs=final["jobs"],
                        revoked="RC-03",
                    ),
                    indent=2,
                    ensure_ascii=False,
                ),
                "utf8",
            )

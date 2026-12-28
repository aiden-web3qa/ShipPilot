"""Two paired workstation queues, one real loopback TLS server and one shared parcel."""

import json
import os
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from starlette.requests import Request

from pilot import chain_api, chain_queue, chain_work, net_hub, net_wire, unified_hub
from tests.hub_process import local, process


def station_home(root, station=None, hub=None):
    root.mkdir(parents=True, exist_ok=True)
    repo = SimpleNamespace(home=root, network_home=hub, data={}, env=SimpleNamespace())
    if station:
        repo.node_station = station
        repo.node_home = root / "node"
    repo.chain = chain_queue.Queue(repo)
    return repo


def action(repo, op, **values):
    area = getattr(repo, "node_station", "central")
    who = {"ST-03": "shipping", "RC-02": "returns", "central": "manage"}[area]
    body = dict(command_id=str(uuid4()), station=area, action=op, **values)
    req = Request(
        dict(
            type="http",
            method="POST",
            scheme="http",
            path="/chain/actions",
            server=("127.0.0.1", 35821),
            headers=[(b"idempotency-key", body["command_id"].encode())],
            query_string=b"",
        )
    )
    response = chain_api.handle(repo, req, dict(username="qa-" + who, permissions=[who]), body)
    assert response.status_code == 200
    return json.loads(response.body)


def wait(repo, state, issue=None):
    q = repo.chain

    def row():
        return q.rows(repo.node_station)[0]

    def reached():
        current = row()
        if current["state"] == state and (issue is None or current["issue"] == issue):
            return current
        # These states require human action. A longer wait cannot recover them.
        if current["state"] in chain_queue.BAD:
            raise AssertionError((repo.node_station, state, current["state"], current["issue"]))
        return None

    with q.lock:
        result = q.lock.wait_for(reached, timeout=240)
        assert result, (repo.node_station, state, row()["state"], row()["issue"])
        return result


def test_two_workstations_real_tls_and_restart(tmp_path):
    parcel = "WH1-QA-0024"
    center = tmp_path / "central"
    local(center)
    observed = []
    with process("server", center):
        for station in ["ST-03", "RC-02"]:
            invitation = tmp_path / (station + ".json")
            net_hub.issue(center, station, invitation)
            net_wire.enroll(tmp_path / station / "node", invitation)
    for station in ["ST-03", "RC-02"]:
        root = tmp_path / station
        repo = station_home(root, station)
        with closing(repo.chain):
            reply = action(repo, "capture", parcel=parcel, mode="SIMULATED")
            assert reply["destination"] == "TLS"
            condition = note = ""
            if station == "RC-02":
                received = wait(repo, "CAPTURED")
                action(
                    repo,
                    "inspect",
                    attempt=received["attempt"],
                    condition="INTACT",
                    note="",
                    ice_present=True,
                    other_present=False,
                )
                condition, note = "DAMAGED", "开包检查时发现商品破损"
            item = wait(repo, "REVIEW")
            assert item["net_g"] == 1800
            action(repo, "approve", attempt=item["attempt"], condition=condition, note=note)
            offline = wait(repo, "PENDING", "NET_OFFLINE")
            assert not offline["digest"] and not unified_hub.list_records(center, station=station)
        with process("server", center):
            recovery = station_home(root, station)
            with closing(recovery.chain):
                action(recovery, "retry", attempt=item["attempt"])
                synced = wait(recovery, "SYNCED")
                assert synced["attempt"] == item["attempt"] and synced["receipt"] == item["receipt"]
                (record,) = unified_hub.list_records(center, station=station)
                assert record["digest"] == synced["digest"]
                assert record["chain"]["condition"] == condition
                if station == "RC-02":
                    assert record["summary"]["preliminary"]["condition"] == "INTACT"
                for f in item["files"]:
                    remote = unified_hub.read(center, item["attempt"], f["name"])
                    assert remote == chain_work.local_bytes(recovery.chain.root, item, f["name"])
                    assert sha256(remote).hexdigest() == f["sha256"]
                observed.append(
                    dict(
                        station=station,
                        parcel=parcel,
                        attempt=item["attempt"],
                        receipt=item["receipt"],
                        digest=record["digest"],
                        condition=condition,
                        net_g=record["net_g"],
                        matched_files=len(item["files"]),
                        central_files=len(record["files"]),
                        offline=offline["issue"],
                    )
                )
    assert len(unified_hub.list_records(center, parcel=parcel)) == 2
    assert len({row["receipt"] for row in observed}) == 2
    management = station_home(tmp_path / "manager", hub=center)
    with closing(management.chain):
        for row in observed:
            checked = action(management, "verify", attempt=row["attempt"])
            assert checked["destination"] == "HUB"
            assert next(r for r in checked["rows"] if r["attempt"] == row["attempt"])["verified_at"]
    if os.getenv("CHAIN_PAIR_REPORT"):
        file = Path(os.environ["CHAIN_PAIR_REPORT"])
        with file.open("x", encoding="utf8") as out:
            json.dump(
                dict(transport="TLS-loopback", hardware="SIMULATED", verified=True, rows=observed),
                out,
                ensure_ascii=False,
                indent=2,
            )

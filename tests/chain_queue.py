"""Gateway and durable job tests. No warehouse, credentials, or external hardware."""

import json
import sqlite3
import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest
from starlette.requests import Request

from core.common import Problem
from pilot import chain_api as api
from pilot import chain_queue as model
from pilot import chain_work as work


def cmd(op="capture", station="ST-03", **kwargs):
    if op == "capture":
        kwargs = {"mode": "SIMULATED", "parcel": "BOX-0181", **kwargs}
    return dict(action=op, station=station, command_id=str(uuid4()), **kwargs)


def capture(root, row, prompt, cancel):
    return dict(
        state="REVIEW" if row["station"] == "ST-03" else "CAPTURED", net_g=1800, receipt=str(uuid4())
    )


def finish(root, row, hub, node):
    return dict(state="SYNCED", digest="a" * 64)


def wait(q, state, station="ST-03"):
    with q.lock:
        assert q.lock.wait_for(
            lambda: q.rows(station) and q.rows(station)[0]["state"] == state, timeout=5
        ), q.rows(station)
        return q.rows(station)[0]


def post(attempt, station="ST-03", condition="", note=""):
    return cmd("approve", station, attempt=attempt, condition=condition, note=note)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(work, "capture", capture)
    monkeypatch.setattr(work, "seal", finish)
    repo = SimpleNamespace(home=tmp_path, data={}, env=SimpleNamespace(), network_home=None)
    yield repo
    if getattr(repo, "chain", None):
        repo.chain.close()


@pytest.fixture
def q(repo):
    repo.chain = model.Queue(repo)
    return repo.chain


def test_restart_and_deduplication(repo):
    q = repo.chain = model.Queue(repo)
    op = cmd()
    q.command("chen", op)
    first = wait(q, "REVIEW")
    q.close()
    q = repo.chain = model.Queue(repo)
    q.command("chen", op)
    assert q.rows("ST-03") == [first]
    for actor, command, error in [
        ("li", op, "CHAIN_STALE"),
        ("chen", dict(op, parcel="BOX-0029"), "CHAIN_STALE"),
        ("chen", cmd(), "CHAIN_DUPLICATE"),
        ("chen", cmd("archive", attempt=first["attempt"]), "CHAIN_STALE"),
    ]:
        with pytest.raises(Problem, match=error):
            q.command(actor, command)
    submit = post(first["attempt"])
    q.command("chen", submit)
    committed = wait(q, "SYNCED")
    q.command("chen", submit)
    assert q.rows("ST-03") == [committed] and committed["approved_by"] == "chen"
    with pytest.raises(Problem, match="CHAIN_STALE"):
        q.command("chen", post(first["attempt"]))


def test_crash_preserves_material_and_never_recaptures(repo):
    q = repo.chain = model.Queue(repo)
    q.command("chen", cmd())
    old = wait(q, "REVIEW")
    q.close()
    path = q.root / "queue.sqlite3"
    evidence = q.root / "jobs" / old["attempt"] / "partial"
    evidence.parent.mkdir(parents=True)
    evidence.write_bytes(b"original")
    with sqlite3.connect(path) as c:
        old.update(state="WAITING", prompt="扫码", prompt_id=uuid4().hex)
        c.execute("update job set state='WAITING', doc=?", (json.dumps(old),))
    c.close()
    q = repo.chain = model.Queue(repo)
    row = wait(q, "INTERRUPTED")
    assert not row["prompt"] and not row["prompt_id"] and evidence.read_bytes() == b"original"
    q.command("chen", cmd("archive", attempt=row["attempt"]))
    assert wait(q, "ARCHIVED")["attempt"] == old["attempt"]


def test_offline_preserves_and_replays_on_restart(repo, monkeypatch):
    sends = []

    def broken(root, row, hub, node):
        sends.append(row["attempt"])
        if len(sends) == 1:
            raise Problem(503, "NET_OFFLINE")
        return finish(root, row, hub, node)

    monkeypatch.setattr(work, "seal", broken)
    q = repo.chain = model.Queue(repo)
    q.command("chen", cmd())
    row = wait(q, "REVIEW")
    q.command("chen", post(row["attempt"]))
    with q.lock:
        assert q.lock.wait_for(lambda: q.rows("ST-03")[0]["issue"] == "NET_OFFLINE", 5)
    assert not wait(q, "PENDING")["digest"]
    q.close()
    q = repo.chain = model.Queue(repo)
    q.command("chen", cmd("retry", attempt=row["attempt"]))
    assert wait(q, "SYNCED")["receipt"] == row["receipt"]
    assert sends == [row["attempt"]] * 2


def test_cancel_during_prompt_and_archive_not_overwritten(q, monkeypatch):
    released = threading.Event()

    def action(root, row, prompt, cancel):
        assert not prompt("清空秤盘")
        released.wait(3)
        return capture(root, row, prompt, cancel)

    monkeypatch.setattr(work, "capture", action)
    q.command("chen", cmd())
    row = wait(q, "WAITING")
    assert row["prompt_id"]
    with pytest.raises(Problem, match="CHAIN_BUSY"):
        q.command("chen", cmd(parcel="NEW-020"))
    with pytest.raises(Problem, match="CHAIN_STALE"):
        q.command("chen", cmd("confirm", attempt=row["attempt"], prompt_id="stale"))
    q.command("chen", cmd("cancel", attempt=row["attempt"]))
    q.command("chen", cmd("archive", attempt=row["attempt"]))
    released.set()
    with q.lock:
        assert q.lock.wait_for(lambda: q.active is None, 5)
    assert wait(q, "ARCHIVED")["issue"] == "CANCELLED"


def test_confirmation_is_single_use(q, monkeypatch):
    def action(root, row, prompt, cancel):
        assert prompt("第一步")
        assert prompt("第二步")
        return capture(root, row, prompt, cancel)

    monkeypatch.setattr(work, "capture", action)
    q.command("chen", cmd())
    row = wait(q, "WAITING")
    op = cmd("confirm", attempt=row["attempt"], prompt_id=row["prompt_id"])
    q.command("chen", op)
    second = wait(q, "WAITING")
    assert second["prompt_id"] != row["prompt_id"]
    q.command("chen", op)
    assert wait(q, "WAITING") == second
    with pytest.raises(Problem, match="CHAIN_STALE"):
        q.command("chen", dict(op, command_id=str(uuid4())))
    q.command("chen", dict(op, command_id=str(uuid4()), prompt_id=second["prompt_id"]))
    wait(q, "REVIEW")


def test_returns_require_completed_inspection(q, monkeypatch):
    def inspect(root, row, prompt, cancel):
        assert row["condition"] == "DAMAGED"
        return dict(
            state="REVIEW", net_g=2040, weights=dict(goods_g=2040, packaging_g=180, ice_g=0, other_g=60)
        )

    monkeypatch.setattr(work, "inspect", inspect)
    station = "RC-02"
    q.command("wang", cmd(station=station))
    a = wait(q, "CAPTURED", station)["attempt"]
    with pytest.raises(Problem, match="CHAIN_STALE"):
        q.command("wang", post(a, station, "INTACT"))
    with pytest.raises(Problem, match="CHAIN_NOT_FOUND"):
        q.command("chen", post(a))
    q.command(
        "wang",
        cmd(
            "inspect",
            station,
            attempt=a,
            condition="DAMAGED",
            note="箱角破损",
            ice_present=False,
            other_present=True,
        ),
    )
    assert wait(q, "REVIEW", station)["weights"]["other_g"] == 60
    q.command("wang", post(a, station, "SHORT", "清单缺一件"))
    final = wait(q, "SYNCED", station)
    assert final["note"] == "清单缺一件" and final["net_g"] == 2040


@pytest.mark.parametrize(
    "bad", ["short", "ABC5", 123, None, "-12345", "A" * 41, "A/12345", "AB 001", "汉字123456"]
)
def test_reject_invalid_parcel(bad):
    with pytest.raises(Problem, match="CHAIN_PARCEL"):
        model.validate(cmd(parcel=bad))


@pytest.mark.parametrize(
    "fields",
    [
        dict(note=" "),
        dict(note="a" * 161),
        dict(note="a\nb"),
        dict(note=5),
        dict(condition="NONE"),
        dict(ice_present=1),
        dict(other_present="0"),
        dict(attempt="abc"),
        dict(command_id="f" * 32),
        dict(condition={}),
        dict(extra=True),
    ],
)
def test_bad_inspection(fields):
    request = cmd(
        "inspect",
        "RC-02",
        attempt=uuid4().hex,
        condition="DAMAGED",
        note="缺角",
        ice_present=True,
        other_present=False,
    )
    with pytest.raises(Problem, match="CHAIN_INPUT"):
        model.validate(dict(request, **fields))


@pytest.mark.parametrize("case", ["protection", "station", "paused", "pending"])
def test_operating_holds_block_new_capture(q, case):
    q.repo.data.update(
        dict(
            protection={"protection": {"stations": ["ST-03"]}},
            station={"switching": {"paused": ["ST-03"]}},
            paused={"switching": {"paused": ["service"]}},
            pending={"pending": {"expires": "2999-01-01T00:00:00Z"}},
        )[case]
    )
    with pytest.raises(Problem, match="CHAIN_BUSY"):
        q.command("chen", cmd())
    assert not q.rows("ST-03")


def test_hardware_never_falls_back_to_sample(q):
    with pytest.raises(Problem, match="CHAIN_CONFIG"):
        q.command("chen", cmd(mode="HARDWARE"))
    assert not q.rows("ST-03")


def get(repo, permission, query, resource="state"):
    req = Request(
        dict(
            type="http",
            server=("127.0.0.1", 1234),
            path="/chain/" + resource,
            scheme="http",
            method="GET",
            headers=[],
            query_string=query.encode(),
        )
    )
    return api.handle(repo, req, dict(username="test", permissions=[permission]), {})


@pytest.mark.parametrize(
    "role,station",
    [
        ("returns", "ST-03"),
        ("shipping", "RC-02"),
        ("audit", "central"),
        ("manage", "ST-03"),
        ("accounts", "RC-02"),
        ("risk", "central"),
        ("shipping", "central"),
    ],
)
def test_station_scope(repo, role, station):
    with pytest.raises(Problem, match="CHAIN_DENIED"):
        get(repo, role, "station=" + station)
    assert not hasattr(repo, "chain")


def test_paired_node_has_no_central_privileges(repo):
    repo.node_home = repo.home / "node"
    repo.node_station = "ST-03"
    for role, station in [("returns", "RC-02"), ("manage", "central")]:
        with pytest.raises(Problem, match="CHAIN_DENIED"):
            get(repo, role, "station=" + station)
    result = json.loads(get(repo, "shipping", "station=ST-03").body)
    assert result["destination"] == "TLS" and not result["configured"]


@pytest.mark.parametrize(
    "name",
    ["../scan.json", "clips/../secret", "access.json", "server.key", "C:/boot.ini", "previews/demo.mp4"],
)
def test_invalid_original_path(repo, name):
    with pytest.raises(Problem, match="CHAIN_INPUT"):
        get(repo, "shipping", f"station=ST-03&attempt={uuid4().hex}&name={name}", "file")


@pytest.mark.parametrize("station", ["ST-03", "RC-02"])
def test_visual_rejection_is_terminal(q, station):
    q.command("user", cmd(station=station))
    row = wait(q, "CAPTURED" if station == "RC-02" else "REVIEW", station)
    attempt = row["attempt"]
    q.command("user", cmd("reject", station, attempt=attempt))
    saved = wait(q, "ARCHIVED", station)
    assert saved["issue"] == "MANUAL_HOLD" and saved["receipt"] == row["receipt"]
    with pytest.raises(Problem, match="CHAIN_STALE"):
        q.command("user", post(attempt, station, "INTACT" if station == "RC-02" else ""))


@pytest.mark.parametrize("station", ["ST-03", "RC-02"])
@pytest.mark.parametrize("fault", ["none", "missing", "mismatch", "no_config", "failure"])
def test_inventory_redaction_and_role(q, monkeypatch, station, fault):
    from pilot import field_camera, field_serial
    from tests.field_camera import config
    from tests.field_serial import profile

    devices = profile()
    cameras = config()
    folder = q.root / "config" / station
    if fault != "no_config":
        folder.mkdir(parents=True)
        (folder / "serial.json").write_text(json.dumps(devices))
        (folder / "cameras.json").write_text(json.dumps(cameras))

    def ports():
        if fault == "failure":
            raise ValueError("SECRET-DEVICE-INFO")
        return (
            []
            if fault == "missing"
            else [
                dict(devices[role], port=f"COM{index + 1}")
                for index, role in enumerate(("scanner", "scale"))
            ]
        )

    monkeypatch.setattr(field_serial, "list_devices", ports)
    monkeypatch.setattr(
        field_camera,
        "list_devices",
        lambda: [cameras["top"], "wrong" if fault == "mismatch" else cameras["side"]],
    )
    action = cmd("inventory", station)
    q.command("user", action)
    with q.lock:
        assert q.lock.wait_for(lambda: q.active is None, 6)
    q.command("user", action)
    result = q.inventory[station]
    assert result["matched"] is (fault == "none") and not result["acquired"]
    assert result["cameras"] == 2
    assert bool(result["issues"]) is (fault != "none")
    audit = q.db.execute("select detail from history where action='inventory'").fetchall()
    assert len(audit) == 1 and json.loads(audit[0][0]) == result
    assert all(tag not in str(audit) for tag in ("PRIVATE", "SECRET", "COM1", "vid_"))
    assert not q.rows(station)


def test_inventory_excludes_concurrent_capture(q, monkeypatch):
    gate = threading.Event()
    monkeypatch.setattr(
        work, "inventory", lambda *args: gate.wait(5) and dict(at="now", serial=0, cameras=0)
    )
    q.command("user", cmd("inventory"))
    try:
        with pytest.raises(Problem, match="CHAIN_BUSY"):
            q.command("user", cmd())
    finally:
        gate.set()

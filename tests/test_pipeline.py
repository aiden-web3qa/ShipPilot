import json
import time

import httpx
import psycopg
import pytest

from core.common import Problem
from edge.runtime import transaction
from edge.sync import sync
from lab.replay import read
from tests.test_service import key


@pytest.fixture(scope="module")
def line(tmp_path_factory):
    from lab.cluster import temporary
    from lab.runtime import laboratory
    from lab.server import serve

    with (
        temporary() as pg,
        laboratory(pg, tmp_path_factory.mktemp("pipeline")) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, timeout=20, trust_env=False) as h,
    ):
        seed(env, h)
        yield env, h


def seed(env, h):
    exchanges = read("02")["exchanges"]
    for i in (0, 7):
        r = h.post(exchanges[i]["path"], json=exchanges[i]["body"], headers=env.headers("adapter", key()))
        r.raise_for_status()


def make_session(env, h, station="ST-03", reconnect=False, label="A-01", unknown=False, unpack=False):
    who = "picker" if station == "ST-03" else "receiver"

    def local(cmd):
        return {**env.local_headers(station), "Idempotency-Key": cmd["command_id"]}

    ticket = h.post("/v1/shifts", headers=env.headers(who, key(), station), json=env.shift_body(station))
    ticket.raise_for_status()
    tid = ticket.json()["body"]["shift_ticket_id"]
    st = h.get("/edge/v1/station", headers=env.headers(who, None, station)).json()
    b = dict(
        command_id=key(),
        station_version=st["station_version"],
        shift_ticket_id=tid,
        scan_value="OUT-0081" if station == "ST-03" else "IN-9016",
        source="GUN",
        purpose="SHIPMENT" if station == "ST-03" else "RETURN",
        unreadable_reason=None,
        local_ticket_id=label,
    )
    if unknown:
        b.update(source="MANUAL", scan_value=None, unreadable_reason="label damaged")
    r = h.post("/edge/v1/scans", headers=local(b), json=b)
    assert r.status_code == 202, r.text
    sid = r.json()["session_id"]

    def read_status():
        return h.get("/edge/v1/sessions/" + sid, headers=env.local_headers(station)).json()

    for _ in range(80):
        if read_status()["state"] == "RECORDING":
            break
        time.sleep(0.05)
    assert read_status()["state"] == "RECORDING"

    def physical(action, data):
        r = h.post(
            "/lab/device?station=" + station + "&action=" + action + "&sid=" + sid,
            headers={"X-Lab-Key": env.session},
            json=data,
        )
        assert r.is_success, r.text

    if unpack:
        physical("outside", dict(slot="R-29", hand_off_id="RUN-29"))
    if reconnect:
        env.supervisor.reset[(station, "side")] = 160
    env.supervisor.replay(
        sid,
        "standard",
        measurements=dict(packaging_g=180, ice_g=300 if station == "ST-03" else 0, other_tare_g=0),
    )

    def command(action, **data):
        u = dict(
            command_id=key(),
            session_version=read_status()["session_version"],
            controller_epoch=st["controller_epoch"],
            shift_ticket_id=tid,
            action=action,
            **data,
        )
        r = h.post("/edge/v1/sessions/" + sid + "/commands", headers=local(u), json=u)
        assert r.is_success, r.text
        return r.json()

    if unpack:
        physical("unpack", {})
    command(
        "SET_TARE",
        packaging_g=180,
        ice_g=300 if station == "ST-03" else 0,
        other_tare_g=0,
        tare_record_id=key(),
    )
    if unpack:
        physical("components", dict(goods_g=2100))
    time.sleep(0.25)
    assert command("SEAL", weight_version=2, seal_ref="S-012")["state"] == "CLOSING"
    assert read_status()["state"] == "SEALED", read_status()
    with transaction(env.edge) as c:
        row = c.execute(
            "select * from sealed_manifest join local_session using(tenant,evidence_id) where session_id=?",
            (sid,),
        ).fetchone()
        return row["evidence_id"]


def submit(env, h, eid, job=True, faults=None):
    with transaction(env.edge) as c:
        m = json.loads(
            c.execute("select body from sealed_manifest where evidence_id=?", (eid,)).fetchone()[0]
        )
    return sync(
        env.edge,
        env.boot,
        eid,
        h,
        lambda cmd=None: env.headers(m["operator_id"], cmd, m["station_id"]),
        env.keys,
        env.worker.once if job else None,
        faults,
    )


def test_D14_complete_manifest(line):
    env, h = line
    eid = make_session(env, h)
    with transaction(env.edge) as c:
        from edge.manifest import canonical

        row = c.execute("select * from sealed_manifest where evidence_id=?", (eid,)).fetchone()
        m = json.loads(row["body"])
        assert row["body"] == canonical(m)
        assert len(m["assets"]) == 7 and m["weight"]["net_weight_g"] == 1800
        assert "order_id" not in m and json.loads(row["binding_json"])["package_id"] == "P-01"
        assert (
            c.execute("select count(*) from segment_clock where evidence_id=?", (eid,)).fetchone()[0] == 4
        )
        import sqlite3

        with pytest.raises(sqlite3.IntegrityError):
            c.execute("update sealed_manifest set sha256='x' where evidence_id=?", (eid,))
    result = submit(env, h, eid)
    assert (
        result["integrity"] == "VERIFIED"
        and result["version"] == 2
        and result["completeness"] == "COMPLETE"
    )
    assert result["binding"] == "BOUND" and result["time_proof"] == "SERVER_SIGNED"


def test_D13_side_reconnect_gap(line):
    env, h = line
    eid = make_session(env, h, "RC-02", True, "B-02")
    with transaction(env.edge) as c:
        m = json.loads(
            c.execute("select body from sealed_manifest where evidence_id=?", (eid,)).fetchone()[0]
        )
        clips = [a for a in m["assets"] if a["view"] == "side" and not a["source_asset_id"]]
        assert len(clips) >= 2 and all(
            a["clock"]["first_mono_ms"] < b["clock"]["first_mono_ms"]
            for a, b in zip(clips, clips[1:], strict=False)
        )
        assert sum(g.endswith("RECONNECT") for g in m["gaps"]) == 1
        assert m["gaps"] and m["weight"]["net_weight_g"] == 2100
    result = submit(env, h, eid)
    assert (
        result["return_id"] == "R-01"
        and result["integrity"] == "VERIFIED"
        and result["completeness"] == "PARTIAL"
    )
    assert "GAPS" in result["missing_items"]


def test_D18_corrupt_object_quarantines(line):
    env, h = line
    eid = make_session(env, h)
    assert submit(env, h, eid, False)["integrity"] == "VERIFYING"
    with env.app.state.db.transaction("DEMO") as c:
        a = c.execute("select * from asset where evidence_id=%s order by seq", (eid,)).fetchone()
    p = env.storage.path(a["object_ref"], a["version_id"])
    with p.open("r+b") as f:
        f.write(b"X")
    assert env.worker.once()
    r = h.get("/v1/evidence/" + eid, headers=env.headers("reviewer")).json()
    assert r["integrity"] == "QUARANTINED" and r["receipt"] is None
    with pytest.raises(Problem):
        submit(env, h, eid)
    with transaction(env.edge) as c:
        assert c.execute("select frozen from transfer where evidence_id=?", (eid,)).fetchone()[0]


def test_D18_after_sign_rolls_back(line):
    env, h = line
    eid = make_session(env, h, "RC-02", unknown=True)
    assert submit(env, h, eid, False)["integrity"] == "VERIFYING"
    env.storage.abort_after_sign = True
    with pytest.raises(OSError):
        env.worker.once()
    with psycopg.connect(env.owner) as c:
        receipt = c.execute(
            "select receipt_id,canonical_body,signature_b64 from ship_p1.receipt where evidence_id=%s",
            (eid,),
        ).fetchone()
        assert receipt is not None and receipt[2] is None
        c.execute(
            "update ship_p1.job set available_at=clock_timestamp() where kind='VERIFY' and business_key=%s",
            (eid,),
        )
    assert env.worker.once()
    result = submit(env, h, eid)
    assert result["binding"] == "UNBOUND" and result["completeness"] == "PARTIAL" and result["version"] == 2
    import rfc8785

    assert str(receipt[0]) == result["receipt"]["body"]["receipt_id"] and bytes(
        receipt[1]
    ) == rfc8785.dumps(result["receipt"]["body"])
    with psycopg.connect(env.owner) as c:
        assert c.execute(
            "select count(*) from ship_p1.outbox where event_type='EVIDENCE_VERIFIED' and resource_id=%s",
            (eid,),
        ).fetchone() == (1,)


def multipart(env, h):
    from core.common import digest
    from edge.manifest import canonical
    from edge.seal import fingerprint

    eid = make_session(env, h)
    with transaction(env.edge) as c:
        m = json.loads(
            c.execute("select body from sealed_manifest where evidence_id=?", (eid,)).fetchone()[0]
        )
    # Make a new, independent trace-only case with three non-identical portions.
    eid = key()
    aid = key()
    rel = f"recordings/DEMO/ST-03/{eid}/{aid}/{aid}.json"
    path = env.edge.parent / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as f:
        f.write(b'{"simulated":"')
        for symbol in (b"a", b"b"):
            for _ in range(16):
                f.write(symbol * 1048576)
        f.write(b'"}')
    size, sha = fingerprint(path)
    trace = dict(m["assets"][-1], asset_id=aid, seq=1, bytes=size, sha256=sha)
    m.update(assets=[trace], evidence_id=eid, session_id=key(), gaps=["DEMO_NO_MEDIA"])
    body = canonical(m)
    binding = dict(
        order_id=None, return_id=None, package_id=None, mapping_version=None, parent_evidence_id=None
    )
    with transaction(env.edge) as c:
        c.execute(
            "insert into local_session values('DEMO',?,'ST-03',?,?,?,1,1,'SEALED')",
            (m["session_id"], eid, m["shift_ticket_id"], env.boot),
        )
        c.execute("insert into local_asset values('DEMO',?,?,1,?,?,?,'HASHED')", (eid, aid, rel, size, sha))
        c.execute(
            "insert into sealed_manifest values('DEMO',?,?,?,?,?)",
            (eid, digest(m), body, json.dumps(binding), m["recorded_at"]),
        )
        c.execute(
            "insert into transfer(tenant,evidence_id,manifest_sha256,state) values('DEMO',?,?,'HASHED')",
            (eid, digest(m)),
        )
    env.storage.expire_once = True
    env.storage.lose_merge = True
    base = len(env.storage.events)
    with pytest.raises(httpx.ConnectError):
        submit(env, h, eid, False, {"interrupt_at": 2})
    with transaction(env.edge) as c:
        assert (
            c.execute(
                "select count(*) from saved_part join upload_attempt using(tenant,upload_id) where evidence_id=?",
                (eid,),
            ).fetchone()[0]
            == 2
        )
        c.execute("update transfer set retry_after_utc=null where evidence_id=?", (eid,))
    result = submit(env, h, eid, True, {"drop_complete": True})
    assert result["integrity"] == "VERIFIED" and result["completeness"] == "PARTIAL"
    events = env.storage.events[base:]
    assert [e["number"] for e in events if e["op"] == "PUT"] == [1, 2, 3], events
    assert sum(e["op"] == "MERGE" for e in events) == 1
    url = "/v1/uploads/" + events[0]["upload"]

    def headers(k=None):
        return env.headers("picker", k, "ST-03")

    page = h.get(url, headers=headers()).json()
    assert page["next_cursor"]
    last = h.get(url + "?cursor=" + page["next_cursor"], headers=headers()).json()
    done = h.post(
        url + "/complete",
        json=dict(parts=page["parts"] + last["parts"], manifest_sha256=digest(m)),
        headers=headers(key()),
    )
    assert done.is_success and done.json()["version_id"] == page["version_id"]
    with transaction(env.edge) as c:
        records = [r[0] for r in c.execute("select detail from retry_log where evidence_id=?", (eid,))]
        assert "RENEW_GRANT" in records and "READ_AFTER_MERGE" in records
    return dict(events=events, retries=records, pages=[page, last], result=result)


def test_D17_resume_two_of_three(line):
    report = multipart(*line)
    assert report["result"]["receipt"]["body"]["objects"][0]["bytes"] > 32 * 1024**2


def test_D17_lease_and_grant_replay(line):

    from edge.uploader import Lease

    env, h = line
    eid = make_session(env, h)
    l1 = Lease(env.edge, eid, env.boot)
    with pytest.raises(Problem):
        Lease(env.edge, eid, env.boot)
    with transaction(env.edge) as c:
        c.execute("update transfer_lease set tick_until=0 where evidence_id=?", (eid,))
        rec = c.execute("select * from sealed_manifest where evidence_id=?", (eid,)).fetchone()
        m = json.loads(rec["body"])
        a = m["assets"][0]
        raw = (
            env.edge.parent
            / c.execute("select rel_path from local_asset where asset_id=?", (a["asset_id"],)).fetchone()[0]
        ).read_bytes()
    l2 = Lease(env.edge, eid, env.boot)
    assert l2.epoch > l1.epoch and not l1.release()
    with transaction(env.edge) as c:
        with pytest.raises(Problem):
            l1.guard(c)
    assert l2.release()

    def post(path, b):
        r = h.post(path, json=b, headers=env.headers("picker", key(), "ST-03"))
        assert r.is_success, r.text
        return r.json()

    post("/v1/evidence", dict(manifest=m, manifest_sha256=rec["sha256"], **json.loads(rec["binding_json"])))
    uid = post("/v1/uploads", dict(evidence_id=eid, asset_id=a["asset_id"], manifest_sha256=rec["sha256"]))[
        "upload_id"
    ]
    path = "/v1/uploads/" + uid
    body = dict(number=1, bytes=len(raw), sha256=a["sha256"])
    grant = post(path + "/parts", body)
    assert h.put(grant["url"], content=raw).status_code == 403
    assert h.put(grant["url"], content=raw[::-1], headers=grant["headers"]).status_code == 422
    put = h.put(grant["url"], content=raw, headers=grant["headers"])
    done = post(
        path + "/complete",
        dict(parts=[dict(body, etag=put.headers["etag"])], manifest_sha256=rec["sha256"]),
    )
    assert h.put(grant["url"], content=raw, headers=grant["headers"]).is_success
    u = h.get(path, headers=env.headers("picker", None, "ST-03")).json()
    assert u["version_id"] == done["version_id"] and u["parts"] == done["parts"]
    with env.app.state.db.transaction("DEMO") as c:
        assert env.storage.orphan_count(c) >= 1
    assert submit(env, h, eid)["integrity"] == "VERIFIED"


def test_D15_offline_pressure_and_ticket(line):
    env, h = line
    from edge.db import connect
    from edge.seal import fingerprint
    from tests.test_station import command, packet, send, station

    before = make_session(env, h)
    sv = env.supervisor
    with connect(env.edge) as c:
        files = [
            env.root / r[0]
            for r in c.execute("select rel_path from local_asset where evidence_id=?", (before,))
        ]
        c.execute("update transfer set frozen=1 where evidence_id=?", (before,))
    original = [fingerprint(p) for p in files]
    b = packet(h, env)
    preview = env.root / "previews" / "test.preview.jpg"
    preview.parent.mkdir(exist_ok=True)
    preview.write_bytes(b"preview")
    try:
        sv.offline.add("ST-03")
        sv.simulated_usage = 70
        assert sv.storage()["action"] == "CLEAR_PREVIEW" and not preview.exists()
        sv.simulated_usage = 85
        assert sv.storage()["action"] == "REQUEST_RELEASE"
        sv.simulated_usage = 95
        assert station(h, env)["state"] == "PAUSED"
        assert send(h, env, b).status_code == 409
        assert [fingerprint(p) for p in files] == original
        sv.simulated_usage = 60
        sid = send(h, env, b).json()["session_id"]
        from tests.test_station import wait

        wait(h, env, sid)
        command(h, env, sid, "ABORT", reason="offline transfer").raise_for_status()
        gate = env.local.gates["DEMO", "ST-03"]
        gate.revoked = True
        b.update(command_id=key(), station_version=station(h, env)["station_version"])
        assert send(h, env, b).status_code == 403
    finally:
        sv.simulated_usage = None
        sv.offline.discard("ST-03")
    assert [fingerprint(p) for p in files] == original


def test_D17_ambiguous_version_isolated(line):
    env, h = line
    eid = make_session(env, h)
    from edge.uploader import Client, Lease

    lease = Lease(env.edge, eid, env.boot)
    client = Client(h, lambda cmd=None: env.headers("picker", cmd, "ST-03"), lease)
    try:
        with transaction(env.edge) as c:
            row = c.execute("select * from sealed_manifest where evidence_id=?", (eid,)).fetchone()
            m = json.loads(row["body"])
            a = m["assets"][0]
            rel = c.execute(
                "select rel_path from local_asset where asset_id=?", (a["asset_id"],)
            ).fetchone()[0]
        client.call(
            "/v1/evidence",
            dict(manifest=m, manifest_sha256=row["sha256"], **json.loads(row["binding_json"])),
        )
        desc = client.call(
            "/v1/uploads", dict(asset_id=a["asset_id"], evidence_id=eid, manifest_sha256=row["sha256"])
        )
        for _ in range(2):
            dest = env.storage.path(desc["upload_id"], key())
            dest.parent.mkdir(exist_ok=True, parents=True)
            dest.write_bytes(b"AMBIGUOUS")
        with pytest.raises(Problem) as err:
            client.send(a, row["sha256"], rel)
        assert err.value.code == "OBJECT_NOT_UNIQUE"
        assert client.call("/v1/evidence/" + eid)["integrity"] == "QUARANTINED"
    finally:
        lease.release()


def test_D18_restart_receipt_checked(line, tmp_path):
    import shutil

    from edge.db import connect
    from edge.reconcile import recover

    env, h = line
    eid = make_session(env, h)
    assert submit(env, h, eid)["integrity"] == "VERIFIED"
    copy = tmp_path / "station.db"
    with connect(env.edge) as source, connect(copy) as target:
        source.backup(target)
    shutil.copytree(env.root / "recordings", tmp_path / "recordings")
    assert not [r for r in recover(copy, "next", env.keys) if r["evidence_id"] == eid]
    with transaction(copy) as c:
        records = json.loads(
            c.execute("select objects from trusted_receipt where evidence_id=?", (eid,)).fetchone()[0]
        )
        records[0]["version_id"] = "other"
        c.execute("update trusted_receipt set objects=? where evidence_id=?", (json.dumps(records), eid))
    assert any(
        r["reason"] == "MANIFEST_OR_RECEIPT" and r["evidence_id"] == eid
        for r in recover(copy, "newer", env.keys)
    )
    with transaction(copy) as c:
        assert (
            c.execute("select state,frozen from transfer where evidence_id=?", (eid,)).fetchone()[0]
            == "QUARANTINED"
        )

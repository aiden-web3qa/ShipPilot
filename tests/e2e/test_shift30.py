import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from time import perf_counter

from core.common import now, utc
from edge.runtime import transaction
from edge.seal import fingerprint
from lab.replay import read
from tests.test_pipeline import make_session, submit
from tests.test_returns import create
from tests.test_service import key
from tests.test_workflow24 import get, post
from tests.test_workflow24 import warehouse as warehouse
from tests.traces30 import save


def test_D29_pair_with_backlog(warehouse):
    env, h = warehouse
    xs = read("02")["exchanges"]
    b = dict(xs[7]["body"], deadline_at=utc(now() + timedelta(days=1)))
    post(warehouse, "returns", b, "adapter", 201)
    started = perf_counter()
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(make_session, env, h, "ST-03", False, "PAIR-A")
        b = pool.submit(make_session, env, h, "RC-02", False, "PAIR-B", False, True)
        pair = [a.result(), b.result()]
    # Drop the upstream connection between sealing and upload.
    env.supervisor.offline.update(["ST-03", "RC-02"])
    down = perf_counter()
    for eid in pair:
        assert h.post("/lab/archive/" + eid, headers={"X-Lab-Key": env.session}).status_code == 409
    with transaction(env.edge) as c:
        before = list(
            c.execute(
                "select evidence_id,asset_id,sha256,file_size,rel_path from local_asset where state='HASHED'"
            )
        )
        assert len(before) >= 15
        queue = c.execute("select count(*) from transfer where state<>'VERIFIED'").fetchone()[0]
        assert queue == 2
    free = shutil.disk_usage(env.root).free
    env.supervisor.offline.clear()
    up = perf_counter()
    for st, who in [("ST-03", "picker"), ("RC-02", "receiver")]:
        resp = h.post("/v1/shifts", headers=env.headers(who, key(), st), json=env.shift_body(st))
        assert resp.is_success
    # Two independent stations submit sealed batches; jobs recheck each pinned version.
    proof = []
    for eid in pair:
        resp = h.post("/lab/archive/" + eid, headers={"X-Lab-Key": env.session})
        assert resp.is_success, resp.text
        proof.append(get(warehouse, "evidence/" + eid))
    again = submit(env, h, pair[-1])
    assert again["receipt"] == proof[-1]["receipt"]
    assert all(r["integrity"] == "VERIFIED" and r["completeness"] == "COMPLETE" for r in proof), proof
    done = perf_counter()
    diff = []
    refs = []
    with env.app.state.db.transaction("DEMO") as c:
        for eid, aid, digest, n, rel in before:
            obj = c.execute(
                "select * from asset where evidence_id=%s and asset_id=%s", (eid, aid)
            ).fetchone()
            if (
                not obj
                or fingerprint(env.root / rel) != (n, digest)
                or fingerprint(env.storage.path(obj["object_ref"], obj["version_id"])) != (n, digest)
            ):
                diff.append(aid)
            refs.append(dict(evidence_id=eid, asset_id=aid, bytes=n, sha256=digest))
        assert (
            c.execute(
                "select count(*) n from receipt where evidence_id=any(%s::uuid[])", (pair,)
            ).fetchone()["n"]
            == 2
        )
    assert not diff
    with transaction(env.edge) as c:
        assert not c.execute("select 1 from transfer where state<>'VERIFIED'").fetchone()
        manifest = json.loads(
            c.execute("select body from sealed_manifest where evidence_id=?", (pair[-1],)).fetchone()[0]
        )
    m = proof[-1]
    ack = post(
        warehouse,
        "returns/R-01/receipts",
        dict(
            xs[14]["body"],
            local_ticket_id="PAIR-B",
            storage_slot="R-29",
            hand_off_id="RUN-29",
            received_at=utc(now()),
            evidence_id=pair[-1],
            mapping_version=m["mapping_version"],
        ),
        "receiver",
        201,
    )
    check = dict(
        xs[15]["body"],
        intake_id=ack["intake_id"],
        evidence_id=pair[-1],
        weight_version=manifest["weight"]["weight_version"],
        asset_ids=[a["asset_id"] for a in manifest["assets"]],
        observed_tracking="IN-9016",
    )
    inspection = post(warehouse, "returns/R-01/inspections", check, "receiver", 202)
    assert "MISSING_MEDIA" not in inspection["alert_flags"]
    state = get(warehouse, "returns/R-01")
    assert state["latest_eval"]["model_version"] is None
    post(
        warehouse,
        "returns/R-01/reviews",
        dict(xs[18]["body"], eval_id=state["latest_eval"]["eval_id"], evidence_ids=pair),
    )
    req = dict(xs[19]["body"], evidence_ids=pair)
    job = post(warehouse, "exports", req, "lead", 202)
    assert env.exports.once()
    url = "exports/" + job["export_id"]
    result = get(warehouse, url, "lead")
    assert result["status"] == "PREVIEW_ONLY"
    # Keep the preview on the existing version while another shipment is recorded.
    from threading import Barrier

    from edge.verify import verify

    barrier = Barrier(4, timeout=12)
    parallel_case = create("mixed29", h, env)

    def simultaneous(call):
        barrier.wait()
        t = perf_counter()
        value = call()
        return value, round((perf_counter() - t) * 1000, 3)

    def check():
        for _ in range(8):
            verify(m["receipt"], manifest, "DEMO", m["receipt"]["body"]["objects"], env.keys)
        return True

    with ThreadPoolExecutor(max_workers=4) as pool:
        ops = [
            lambda: make_session(env, h, label="MIXED-29"),
            lambda: post(warehouse, "returns", parallel_case, "adapter", 201),
            check,
            lambda: h.get("/v1/" + url + "/preview", headers=env.headers("lead")).content,
        ]
        futures = [pool.submit(simultaneous, fn) for fn in ops]
        ((new, sealing), (other, accept), (ok, verification), (pdf, preview)) = [
            f.result() for f in futures
        ]
    assert pdf.startswith(b"%PDF") and ok and other["latest_eval"]["model_version"] is None
    save(
        "mixed.json",
        dict(
            workers=4,
            models=False,
            sealing_ms=sealing,
            accept_ms=accept,
            verify_8_ms=verification,
            preview_ms=preview,
        ),
    )

    assert (
        post(
            warehouse,
            url + "/revocations",
            dict(export_version=result["version"], reason="演练结束"),
            "lead",
        )["status"]
        == "REVOKED"
    )
    assert submit(env, h, new)["integrity"] == "VERIFIED"
    save(
        "pair.json",
        dict(
            kind="SIMULATED_SHORT_REHEARSAL",
            created_s=down - started,
            outage_s=up - down,
            drain_s=done - up,
            free_sample=free,
            backlog=[queue, 0],
            files=refs,
            differences=diff,
            return_id="R-01",
            export=job["export_id"],
            sessions=[a["evidence_id"] for a in proof],
            models=False,
        ),
    )


def test_D29_parallel_manual(warehouse):
    env, h = warehouse

    def measure(i):
        case = create("bench" + str(i), h, env)
        start = perf_counter()
        response = post(warehouse, "returns", case, "adapter", 201)
        elapsed = (perf_counter() - start) * 1000
        assert response["latest_eval"]["model_version"] is None
        return round(elapsed, 3)

    with ThreadPoolExecutor(max_workers=4) as pool:
        times = list(pool.map(measure, range(20)))
    save("latency.json", dict(synthetic=True, workers=4, request_ms=times, p95_ms=sorted(times)[18]))

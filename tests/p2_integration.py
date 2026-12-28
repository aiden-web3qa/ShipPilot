"""Real HTTP, Celery serialization and SQL outbox in one disposable lab."""

import time
from threading import Thread

import psycopg
from fakeredis import TcpFakeServer

from phase2 import ocr
from phase2.runtime import running
from tests.p2_runtime import call, save, submit
from tests.p2_runtime import line as line
from tests.test_workflow24 import case


def test_T12_05_celery_to_store(line, monkeypatch):
    env, _ = line
    rid = case(line, "-9016")[0]["return_id"]
    server = TcpFakeServer(("127.0.0.1", 0), server_type="redis")
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("P2_REDIS_URL", f"redis://127.0.0.1:{server.server_address[1]}/0")
        with running(env) as engine:
            assert engine.enabled and engine.mode == "celery"
            submit(line, rid, reference_seal="F-28")
            submit(line, rid, kind="COMPARE", demo="product")
            end = time.monotonic() + 7
            while True:
                s = call(line, rid)
                if all(s[k]["status"] != "PENDING" for k in engine.limit):
                    break
                assert time.monotonic() < end
                time.sleep(0.08)
            assert all(s[k]["status"] == "READY" and s[k]["attempts"] == 1 for k in engine.limit), (
                engine.failures,
                [(s[k]["status"], s[k]["reason"]) for k in engine.limit],
            )
            assert s["OCR"]["result"]["tracking"]["matched"] is True
            assert s["COMPARE"]["result"]["batch"]["count"] == 3
            with engine.db.transaction("DEMO") as c:
                assert (
                    c.execute("select count(*) n from p2_delivery where send_count>=1").fetchone()["n"] == 2
                )
            save(
                "celery-integration",
                {
                    k: dict(status=s[k]["status"], ms=s[k]["elapsed_ms"], attempts=s[k]["attempts"])
                    for k in engine.limit
                },
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)


def test_T12_03_retake_replaces_slot(line, monkeypatch):
    env, _ = line
    rid = case(line, "one-slot")[0]["return_id"]
    monkeypatch.setitem(env.assist.limit, "OCR", 1)
    old = submit(line, rid)
    new = submit(line, rid, 1, demo="mismatch")
    assert new["status"] == "PENDING" and env.assist.due("OCR") == [new["task_id"]]
    env.assist.process(old["task_id"])
    env.assist.process(new["task_id"])
    assert call(line, rid)["OCR"]["task_id"] == new["task_id"]


def test_T12_01_model_change_and_role_revocation(line, monkeypatch):
    env, _ = line
    rid = case(line, "source-auth")[0]["return_id"]
    task = submit(line, rid)
    with monkeypatch.context() as change:
        change.setattr(ocr, "MODEL_VERSION", "offline-candidate")
        env.assist.process(task["task_id"])
    s = call(line, rid)["OCR"]
    assert s["status"] == "FAILED" and s["reason"] == "MODEL_CHANGED" and s["result"] is None
    retake = submit(line, rid, 1)
    actor = retake["source"]["submitted_by"]
    with psycopg.connect(env.owner, autocommit=True) as c:
        rows = c.execute(
            "update ship_p1.role_scope set revoked_at=clock_timestamp() where tenant_id='DEMO' and actor_id=%s and revoked_at is null returning shop_id,role_code",
            (actor,),
        ).fetchall()
        assert rows
        try:
            env.assist.process(retake["task_id"])
            s = call(line, rid, who="reviewer")["OCR"]
            assert s["status"] == "FAILED" and s["reason"] == "SOURCE_REVOKED" and s["result"] is None
        finally:
            for shop, role in rows:
                c.execute(
                    "update ship_p1.role_scope set revoked_at=null where tenant_id='DEMO' and actor_id=%s and shop_id=%s and role_code=%s",
                    (actor, shop, role),
                )

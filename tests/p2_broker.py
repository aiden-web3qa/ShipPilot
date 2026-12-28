"""The only Redis endpoints used here are private, ephemeral loopback fixtures."""

import json
import os
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from uuid import uuid4

import pytest
from fakeredis import TcpFakeServer

from phase2.broker import running


def test_T12_broker_isolation():
    server = TcpFakeServer(("127.0.0.1", 0), server_type="redis")
    service = Thread(target=server.serve_forever, daemon=True)
    service.start()
    slow, fast = str(uuid4()), str(uuid4())
    started = Event()
    resume = Event()
    read = Event()
    done = Event()
    seen = []
    published = []
    from celery.signals import before_task_publish

    def record_message(sender, body, headers, **kw):
        if headers.get("id") in {slow, fast}:
            published.append((sender, body[0], body[1]))

    before_task_publish.connect(record_message, weak=False)

    class Engine:
        enabled = True
        paused = False
        failures = 0

        def process(self, tid):
            seen.append(tid)
            if tid == slow:
                started.set()
                resume.wait(8)
                done.set()
            elif tid == fast:
                read.set()

    engine = Engine()
    try:
        with running(engine, f"redis://127.0.0.1:{server.server_address[1]}/0") as send:
            with pytest.raises(ValueError):
                send("OCR", "not-a-task")
            with pytest.raises(ValueError):
                send("EXPORT", slow)
            send("COMPARE", slow)
            assert started.wait(4)
            start = monotonic()
            send("OCR", fast)
            assert read.wait(4)
            elapsed = monotonic() - start
            assert not done.is_set()
            resume.set()
            assert done.wait(3)
            assert seen == [slow, fast]
            assert engine.failures == 0
            assert [(tuple(a), kw) for _, a, kw in published] == [((slow,), {}), ((fast,), {})]
            assert published[0][0] != published[1][0]
        if report := os.getenv("P2_REPORT"):
            p = Path(report)
            p.mkdir(parents=True, exist_ok=True)
            (p / "broker.json").write_text(
                json.dumps(
                    dict(
                        transport="Celery Redis over loopback TCP",
                        redis_server="fakeredis.TcpFakeServer",
                        queues=["OCR", "COMPARE"],
                        ocr_ms=round(elapsed * 1000, 2),
                        blocked_compare=True,
                        wire_arguments="one UUID per task",
                        consumed=len(seen),
                        failures=engine.failures,
                    ),
                    indent=2,
                ),
                "utf8",
            )
    finally:
        before_task_publish.disconnect(record_message)
        resume.set()
        server.shutdown()
        server.server_close()
        service.join(2)


def test_T12_broker_rejects_overrides(monkeypatch):
    monkeypatch.setenv("CELERY_BROKER_URL", "memory://")
    with pytest.raises(ValueError):
        with running(None, "redis://127.0.0.1:1/0"):
            pass


def test_T12_broker_stalled_connection():
    from socket import socket
    from types import SimpleNamespace

    engine = SimpleNamespace(enabled=True, paused=False, failures=0)
    with socket() as stalled:
        stalled.bind(("127.0.0.1", 0))
        stalled.listen(16)
        start = monotonic()
        with running(engine, f"redis://127.0.0.1:{stalled.getsockname()[1]}/0") as send:
            queued = Event()
            failed = Event()

            def dispatch():
                try:
                    send("OCR", str(uuid4()))
                except Exception:
                    failed.set()
                finally:
                    queued.set()

            caller = Thread(target=dispatch, daemon=True)
            caller.start()
            assert queued.wait(2.7) and failed.is_set()
            caller.join(1)
        assert monotonic() - start < 4.9

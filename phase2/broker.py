"""Optional embedded Celery consumers for the single-tenant lab.

The PostgreSQL outbox is the source of truth. A worker crash after dequeue
is recovered by redelivery of any unfinished task by the outbox dispatcher.
Each lane owns a distinct task, exchange, queue and consumer thread. No celery
global worker signal handlers are installed in the web application.
"""

import os
import ssl
from contextlib import contextmanager
from threading import Event, Thread
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

KINDS = ("OCR", "COMPARE")


def _id(value):
    if not isinstance(value, str) or len(value) != 36 or str(UUID(value)) != value:
        raise ValueError("invalid task reference")
    return value


def _handle(engine, tid):
    if engine.enabled:
        engine.process(_id(tid))


def _consume(engine, app, binding, task, stop):
    # The dispatcher owns retries, even when Redis or a consumer is unavailable.
    while not stop.is_set():
        try:
            with app.connection_for_read() as conn:
                queue = binding(conn.default_channel)
                queue.declare()
                while not stop.is_set():
                    message = queue.get(no_ack=True, accept=["json"])
                    if message is None:
                        stop.wait(0.05)
                        continue
                    if (
                        message.headers.get("task") != task.name
                        or message.content_type != "application/json"
                    ):
                        continue
                    args, kwargs, _ = message.decode()
                    if (
                        not isinstance(args, list)
                        or len(args) != 1
                        or kwargs
                        or message.headers.get("id") != args[0]
                    ):
                        continue
                    task.run(_id(args[0]))
        except Exception:
            if stop.is_set():
                return
            engine.failures += 1
            stop.wait(0.35)


@contextmanager
def running(engine, redis_url):
    """Yield send(kind, task_id). Only explicitly configured isolated brokers are allowed."""
    from celery import Celery
    from kombu import Exchange, Queue

    if any(
        os.environ.get(k)
        for k in (
            "CELERY_BROKER_URL",
            "CELERY_BROKER_READ_URL",
            "CELERY_BROKER_WRITE_URL",
            "CELERY_CONFIG_MODULE",
            "CELERY_RESULT_BACKEND",
        )
    ):
        raise ValueError("ambient broker configuration refused")
    spec = urlsplit(redis_url)
    if (
        spec.scheme not in {"redis", "rediss"}
        or not spec.hostname
        or ";" in redis_url
        or spec.query
        or spec.fragment
    ):
        raise ValueError("expected a single Redis broker URL")
    key = "ship.p2." + uuid4().hex
    app = Celery(key, broker=redis_url, set_as_current=False)
    lanes = {}
    for kind in KINDS:
        name = key + "." + kind.lower()
        lanes[kind] = Queue(name, Exchange(name, type="direct"), routing_key=name)
    app.conf.update(
        broker_transport_options=dict(
            global_keyprefix=key + ":",
            socket_connect_timeout=0.4,
            socket_timeout=0.65,
            retry_on_timeout=False,
            max_retries=0,
        ),
        broker_use_ssl={"ssl_cert_reqs": ssl.CERT_REQUIRED, "ssl_check_hostname": True}
        if spec.scheme == "rediss"
        else False,
        broker_connection_retry=False,
        broker_connection_timeout=0.5,
        broker_pool_limit=0,
        task_ignore_result=True,
        task_queues=tuple(lanes.values()),
        task_create_missing_queues=False,
        task_serializer="json",
        accept_content=["json"],
        task_publish_retry=False,
        task_protocol=2,
        task_send_sent_event=False,
    )
    stop = Event()
    threads = []
    tasks: dict[str, Any] = {}

    def process(tid):
        _handle(engine, tid)

    def send(kind, tid):
        if kind not in lanes:
            raise ValueError("unknown analysis queue")
        task_id = _id(tid)
        if stop.is_set():
            raise RuntimeError("broker closed")
        if not engine.enabled or engine.paused:
            return
        tasks[kind].apply_async(
            args=(task_id,), task_id=task_id, queue=lanes[kind].name, retry=False, ignore_result=True
        )

    try:
        for kind, queue in lanes.items():
            task = app.task(name=queue.name, shared=False, lazy=False, ignore_result=True)(process)
            tasks[kind] = task
            thread = Thread(
                target=_consume, args=(engine, app, queue, task, stop), daemon=True, name=queue.name
            )
            threads.append(thread)
            thread.start()
        yield send
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=1.0)
        app.close()

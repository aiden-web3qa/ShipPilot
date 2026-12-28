"""Dispatcher and watchdog run independently of the two consumers."""

import os
from contextlib import ExitStack, contextmanager, nullcontext
from threading import Event, Thread


@contextmanager
def running(env):
    from pilot.fault_runtime import blocked, signal
    from pilot.switch_policy import suspended

    engine = env.assist
    done = Event()
    threads = []

    def loop(name, fn, interval):
        def work():
            while not done.wait(interval):
                try:
                    with getattr(env, "freeze", nullcontext()):
                        if done.is_set():
                            return
                        lane = "assist" if name.startswith(("dispatch-", "summary-")) else "workers"
                        if not getattr(env, "paused", False) and not suspended(env, lane):
                            dispatch = name.startswith("dispatch-") or name == "timeout"
                            if dispatch and blocked(env, "queue", "model"):
                                continue
                            try:
                                fn()
                            except Exception:
                                if dispatch:
                                    signal(env, "queue")
                                raise
                except Exception:
                    engine.failures += 1
                    done.wait(0.5)

        thread = Thread(target=work, daemon=True, name=name)
        thread.start()
        threads.append(thread)

    with ExitStack() as stack:
        url = os.getenv("P2_REDIS_URL")
        send = None
        if url:
            try:
                from phase2.broker import running as celery_running

                send = stack.enter_context(celery_running(engine, url))
                engine.mode = "celery"
            except Exception:
                engine.mode = "unavailable"
                engine.enabled = False
                engine.failures += 1
                with getattr(env, "freeze", nullcontext()):
                    signal(env, "queue")

        def serve_lane(k):
            def submit(tid):
                if send:
                    send(k, tid)
                else:
                    engine.process(tid)

            loop("dispatch-" + k, lambda: engine.dispatch(k, submit), 0.15)

        loop("timeout", engine.expire, 0.15)
        for k in ("OCR", "COMPARE"):
            serve_lane(k)

        def first():
            from worker.anchor import run_pending
            from worker.reevaluate import drain

            if not suspended(env, "exports"):
                env.exports.once()
            drain(env.dsns["worker"], "DEMO")
            run_pending(env.dsns, "DEMO", env.vault, env.anchor_sign)

        loop("manual", first, 1.3)

        def checkpoints():
            from phase2.relations import nightly

            with engine.db.transaction("DEMO") as c:
                targets = c.execute("select shop_id,dataset from p2_rel_scope").fetchall()
            for row in targets:
                if not engine.enabled:
                    return
                with engine.db.transaction("DEMO") as c:
                    nightly(c, "DEMO", row["shop_id"], row["dataset"])

        loop("summary-24h", checkpoints, 86400)
        try:
            yield engine
        finally:
            done.set()
            for thread in threads:
                thread.join(6)

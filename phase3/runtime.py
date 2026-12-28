"""Run the paired evaluator separately. Its failure cannot stall business workers."""

from contextlib import contextmanager, nullcontext
from threading import Event, Thread

from phase2.runtime import running as assistance


@contextmanager
def running(env):
    from phase3 import shadow, timeproof
    from pilot.fault_runtime import blocked, signal
    from pilot.switch_policy import suspended

    env.stamp_errors = 0
    env.shadow_errors = 0
    done = Event()

    def watch():
        while not done.wait(3):
            try:
                with getattr(env, "freeze", nullcontext()):
                    if (
                        not getattr(env, "paused", False)
                        and not done.is_set()
                        and not suspended(env, "assist")
                        and not blocked(env, "model")
                    ):
                        try:
                            shadow.capture(env)
                        except Exception:
                            signal(env, "model")
                            raise
            except Exception:
                env.shadow_errors += 1

    def stamp():
        while not done.wait(0.5):
            try:
                with getattr(env, "freeze", nullcontext()):
                    if (
                        not getattr(env, "paused", False)
                        and not done.is_set()
                        and not suspended(env, "workers")
                        and not blocked(env, "stamp")
                    ):
                        try:
                            timeproof.run_once(env)
                        except Exception:
                            signal(env, "stamp")
                            raise
            except Exception:
                env.stamp_errors += 1

    with assistance(env):
        stamps = Thread(target=stamp, name="timeproof", daemon=True)
        stamps.start()
        worker = Thread(target=watch, name="shadow-evaluation", daemon=True)
        worker.start()
        try:
            yield
        finally:
            done.set()
            stamps.join(10)
            if stamps.is_alive():
                raise RuntimeError("timeproof thread still active")
            worker.join(35)
            if worker.is_alive():
                raise RuntimeError("evaluation thread still active")

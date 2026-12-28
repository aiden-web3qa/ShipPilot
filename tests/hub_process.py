"""Test harness for private, disposable WH1 services on the loopback network."""

import json
import os
import socket
import subprocess
import sys
import threading
from contextlib import contextmanager
from queue import Queue

from pilot import net_hub as hub


def local(home):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return hub.initialize(home, port=port)


def spawn(module, *args):
    return subprocess.Popen(
        [sys.executable, "-u", "-m", "pilot.net_" + module, *map(str, args)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf8",
        env=dict(os.environ, PYTHONUTF8="1"),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@contextmanager
def process(module, home):
    args = ["run"] if module == "node" else ["serve", "--console"]
    proc = spawn(module, *args, "--home", home)
    responses: Queue = Queue()

    def drain():
        for line in proc.stdout:
            responses.put(line)
        responses.put(None)

    thread = threading.Thread(target=drain, daemon=True)
    thread.start()

    def command(text=""):
        if text:
            proc.stdin.write(text + "\n")
            proc.stdin.flush()
        line = responses.get(timeout=75)
        assert line, (module, proc.poll())
        return json.loads(line)

    try:
        state = command()
        if module == "server":
            assert state["listening"] and not state["production_open"]
        else:
            assert not state.get("error"), state
        yield command
    finally:
        if proc.poll() is None:
            try:
                proc.stdin.write("stop\n")
                proc.stdin.flush()
                proc.wait(timeout=30)
            except (subprocess.TimeoutExpired, OSError):
                proc.terminate()
                proc.wait(timeout=20)
        thread.join(timeout=10)
        proc.stdin.close()
        proc.stdout.close()
        assert proc.returncode == 0, (module, proc.returncode)

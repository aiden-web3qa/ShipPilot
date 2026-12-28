"""Host only the disposable lab on a random IPv4 loopback port."""

import asyncio
import socket
import sys
import time
from contextlib import contextmanager
from threading import Thread

import uvicorn


@contextmanager
def serve(app):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=port,
                access_log=False,
                log_config=None,
                log_level="error",
                proxy_headers=False,
                timeout_graceful_shutdown=5 if getattr(app.state, "second", False) else None,
                ws="websockets-sansio" if getattr(app.state, "second", False) else "none",
            )
        )

        def start():
            # Browser reloads can reset a socket while Windows Proactor is closing it.
            # A selector loop is local to this network thread. Keep the host policy unchanged.
            if sys.platform == "win32" and getattr(app.state, "second", False):
                asyncio.run(server.serve(sockets=[listener]), loop_factory=asyncio.SelectorEventLoop)
            else:
                server.run(sockets=[listener])

        thread = Thread(target=start, daemon=True)
        thread.start()
        deadline = time.monotonic() + 20
        try:
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    raise RuntimeError("lab startup failed")
                time.sleep(0.025)
            if hasattr(app.state, "bucket"):
                app.state.bucket.origin = f"http://127.0.0.1:{port}"
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(10)
            if thread.is_alive():
                raise RuntimeError("lab shutdown failed")

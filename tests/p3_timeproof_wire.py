"""Independent OpenSSL RFC 3161 verifier for generated test assets only."""

import ctypes
import os
import shutil
import subprocess
from pathlib import Path


def independent_verify(folder):
    exe = shutil.which("openssl")
    if exe:
        args = [
            exe,
            "ts",
            "-verify",
            "-queryfile",
            "request.tsq",
            "-in",
            "response.tsr",
            "-CAfile",
            "root.pem",
        ]
        return subprocess.run(args, cwd=folder, capture_output=True, timeout=12).returncode == 0

    # On the target Windows lab the bundled PostgreSQL distribution ships
    # OpenSSL 3, with all timestamp verification symbols, without a CLI.
    pg = Path(os.getenv("P1_PG_BIN", "node_modules/@embedded-postgres/windows-x64/native/bin"))
    crypto = ctypes.CDLL(str((pg / "libcrypto-3-x64.dll").resolve(strict=True)))
    ptr, num = ctypes.c_void_p, ctypes.c_int

    def bind(name, restype, *types):
        fn = getattr(crypto, name)
        fn.argtypes = types
        fn.restype = restype
        return fn

    def decode(file, spec):
        blob = (folder / file).read_bytes()
        bio = bind("BIO_new_mem_buf", ptr, ctypes.c_char_p, num)(blob, len(blob))
        assert bio
        try:
            result = bind("d2i_" + spec + "_bio", ptr, ptr, ptr)(bio, None)
            assert result
            return result
        finally:
            bind("BIO_free", num, ptr)(bio)

    tsq = decode("request.tsq", "TS_REQ")
    tsr = decode("response.tsr", "TS_RESP")
    root = decode("root.der", "X509")
    ctx = bind("TS_REQ_to_TS_VERIFY_CTX", ptr, ptr, ptr)(tsq, None)
    assert ctx
    try:
        store = bind("X509_STORE_new", ptr)()
        assert store
        bind("TS_VERIFY_CTX_set_store", ptr, ptr, ptr)(ctx, store)
        assert bind("X509_STORE_add_cert", num, ptr, ptr)(store, root) == 1
        # TS_REQ_to_TS_VERIFY_CTX does not request signature checking by default.
        bind("TS_VERIFY_CTX_add_flags", num, ptr, num)(ctx, 1)
        return bind("TS_RESP_verify_response", num, ptr, ptr)(ctx, tsr) == 1
    finally:
        bind("TS_VERIFY_CTX_free", None, ptr)(ctx)
        bind("TS_REQ_free", None, ptr)(tsq)
        bind("TS_RESP_free", None, ptr)(tsr)
        bind("X509_free", None, ptr)(root)

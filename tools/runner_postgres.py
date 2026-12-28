"""Provision a disposable database on the Windows Actions runner, never a Windows service."""

import os
import re
import subprocess
import sys
import traceback
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.verify_baseline import BASE, external_temp, settings


def candidates(root):
    yield BASE / "node_modules/@embedded-postgres/windows-x64/native/bin"
    for major in (18, 17, 16):
        location = root / "PostgreSQL" / str(major) / "bin"
        if all((location / (exe + ".exe")).is_file() for exe in ("initdb", "postgres", "pg_ctl")):
            yield location


def exercise():
    """Test both database paths, including a restart with the same installation."""
    from lab.cluster import temporary
    from lab.server import serve
    from pilot.persist_service import Repository, locked

    stage = "ephemeral"
    try:
        with temporary():
            pass
        with TemporaryDirectory(prefix="ship-return-") as workspace:
            home = Path(workspace)
            for action in ("initialize", "reopen"):
                stage = action
                with locked(home), Repository(home).live() as env, serve(env.app):
                    pass
    except Exception as exc:
        print("PG_STAGE", stage, type(exc).__name__, flush=True)
        for frame in traceback.extract_tb(exc.__traceback__)[-7:]:
            print("PG_DETAIL", Path(frame.filename).name, frame.name, frame.lineno, flush=True)
        if re.fullmatch(r"[A-Z][A-Z_0-9]{2,60}", str(exc)):
            print("PG_DETAIL", str(exc), flush=True)
        for line in str(exc).splitlines():
            if any(k in line.lower() for k in ("initdb:", "pg_ctl:", "fatal:", "could not", "denied")):
                if not re.search("password|user=|://|key=|token|secret=", line, re.I):
                    clean = line.replace(
                        os.environ.get("RUNNER_TEMP", "<temp>").replace("\\", "/"), "<temp>"
                    )
                    print("PG_DETAIL", clean[-178:], flush=True)
        raise SystemExit(1) from None
    print("ready")


def main():
    if os.environ.get("GITHUB_ACTIONS") != "true" or sys.platform != "win32":
        raise SystemExit("This preflight runs only on Windows Actions")
    # The Windows hosted image uses an elevated account. initdb launches a
    # restricted child. Probe an empty directory inside RUNNER_TEMP, not a
    # profile or persistent service location. The fresh DB folders grant access only to the job user.
    shared = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    opts = settings()
    with TemporaryDirectory(dir=shared, prefix="wh1-") as tmp:
        opts.update(external_temp(Path(tmp)))
        for bin_dir in candidates(Path(os.environ["ProgramFiles"])):
            mode = "bundled" if bin_dir.is_relative_to(BASE) else bin_dir.parent.name
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    "from tools.runner_postgres import exercise; exercise()",
                ],
                cwd=BASE,
                env=dict(opts, P1_PG_BIN=str(bin_dir)),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf8",
                errors="replace",
                timeout=130,
            )
            if proc.returncode == 0 and "ready" in proc.stdout.splitlines():
                print("Loopback PostgreSQL ready:", mode, flush=True)
                with Path(os.environ["GITHUB_ENV"]).open("a", encoding="utf8") as env:
                    env.write(f"P1_PG_BIN={bin_dir}\n")
                return
            print("PostgreSQL probe failed:", mode, proc.returncode, flush=True)
            for line in proc.stdout.splitlines():
                if line.startswith(("PG_STAGE ", "PG_DETAIL ")):
                    print(line.replace(tmp, "<temp>")[:220], flush=True)
        raise RuntimeError("Cannot initialize a fresh, isolated PostgreSQL cluster")


if __name__ == "__main__":
    main()

"""Provision a disposable database on the Windows Actions runner, never a Windows service."""

import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.verify_baseline import BASE, external_temp, settings


def candidates(root):
    yield BASE / "node_modules/@embedded-postgres/windows-x64/native/bin"
    for major in (18, 17, 16):
        location = root / "PostgreSQL" / str(major) / "bin"
        if all((location / (exe + ".exe")).is_file() for exe in ("initdb", "postgres", "pg_ctl")):
            yield location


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
                    "from lab.cluster import temporary\nwith temporary(): print('ready')",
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
                if any(k in line.lower() for k in ("initdb:", "error:", "fatal:", "could not", "denied")):
                    print(line.replace(tmp, "<temp>")[:220], flush=True)
        raise RuntimeError("Cannot initialize a fresh, isolated PostgreSQL cluster")


if __name__ == "__main__":
    main()

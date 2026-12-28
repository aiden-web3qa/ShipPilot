"""Reproduce the reviewed isolation cases in pytest's temporary installations."""

import subprocess
import sys
from pathlib import Path


def main():
    root = Path(__file__).resolve().parents[3]
    subprocess.run(
        [sys.executable, "-m", "pytest", "-v", "--tb=short", "tests/switch_recovery.py"],
        cwd=root,
        check=True,
    )


if __name__ == "__main__":
    main()

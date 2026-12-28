"""Open a genuine scratch H06 store using H07. Supply the trusted H06 project root."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path


def require(ok, label):
    if not ok:
        raise RuntimeError(label)


def exercise(profile, old):
    sys.path.insert(0, str(Path.cwd()))
    from pilot.persist_service import Repository, locked
    from tests.identity_floor import get
    from tests.storage_service import action, capture, order, users

    home = profile / "store"
    state = profile / "expected.json"
    with locked(home):
        repo = Repository(home, profile / "backup", witness_root=profile / "witness")
        with repo.live() as env, users(env) as (a, b, h, sender):
            a.timeout = b.timeout = 120
            if old:
                require("switching" not in repo.data, "'switching' not in repo.data")
                order(h)
                row = capture(sender, a)
                point = action(a, "backup")["backups"][0]["id"]
                expected = dict(
                    backup=point,
                    generation=repo.data["active"],
                    receipt=row["receipt"],
                    digest=row["digest"],
                )
                state.write_text(json.dumps(expected), "utf8")
                print("PASS H06 original order, case, receipt and backup")
                return

            from pilot.switch_runtime import defaults
            from tests.switch_flow import NEXT, STATE, act

            expected = json.loads(state.read_text("utf8"))
            current = get(a, STATE)
            require(
                current["active"] == defaults() and (not current["isolated"]),
                "current['active'] == defaults() and (not current['isolated'])",
            )
            require(
                current["counts"]["orders"]
                == current["counts"]["cases"]
                == current["counts"]["receipts"]
                == 1,
                "current['counts']['orders'] == current['counts']['cases'] == current['counts']['receipts'] == 1",
            )
            require(
                action(a, "verify", expected["backup"])["healthy"],
                "action(a, 'verify', expected['backup'])['healthy']",
            )

            def check():
                require(
                    repo.data["active"] == expected["generation"],
                    "repo.data['active'] == expected['generation']",
                )
                rows = get(sender, "/lab/archive?station=ST-03")["rows"]
                require(len(rows) == 1 and rows[0]["verified"], "len(rows) == 1 and rows[0]['verified']")
                require(
                    rows[0]["receipt"] == expected["receipt"] and rows[0]["digest"] == expected["digest"],
                    "rows[0]['receipt'] == expected['receipt'] and rows[0]['digest'] == expected['digest']",
                )

            check()
            for op, fields, target in (
                ("plan", dict(target=NEXT, fault="none"), NEXT),
                ("rollback", {}, defaults()),
            ):
                pending = act(a, get(a, STATE), op, **fields)
                done = act(b, pending, "apply", id=pending["pending"]["id"])
                require(
                    done["active"] == target and done["last"]["status"] == "APPLIED",
                    "done['active'] == target and done['last']['status'] == 'APPLIED'",
                )
                require(not done["last"]["differences"], "not done['last']['differences']")
                check()
            print(
                "PASS H06 store opened by H07, backup verified, v1 to v2 to v1, original receipt and generation unchanged"
            )


if __name__ == "__main__":
    if len(sys.argv) == 2:
        source = Path(sys.argv[1]).resolve(strict=True)
        root = Path(__file__).resolve().parents[3]
        if (
            source == root
            or not (source / "pilot" / "persist_service.py").is_file()
            or (source / "pilot" / "switchboard.py").exists()
        ):
            raise SystemExit("Specify a separate, trusted H06 installation")
        with tempfile.TemporaryDirectory(prefix="h07-prior-") as staging:
            for version, cwd in [("H06", source), ("H07", root)]:
                subprocess.run(
                    [sys.executable, "-B", str(Path(__file__).resolve()), version, staging],
                    cwd=cwd,
                    check=True,
                )
    elif len(sys.argv) == 3 and sys.argv[1] in ("H06", "H07"):
        exercise(Path(sys.argv[2]), sys.argv[1] == "H06")
    else:
        raise SystemExit("Supply a trusted H06 project root")

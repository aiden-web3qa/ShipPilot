"""Abrupt exits run only in disposable child processes created for this test."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

from core.common import now, utc
from edge.db import SQL, connect, migrate
from edge.devices.control import Owner
from edge.media.capture import tick
from edge.media.timeline import Timeline
from edge.reconcile import recover
from edge.runtime import bump, event, load, store, transaction
from edge.scale.service import replay, set_tare
from edge.seal import Archive, Pair

PHASES = ("write", "close", "rename", "hash", "commit")


def simulated(path, phase=None, label="A"):
    def ident():
        return str(uuid4())

    db = path / "test.sqlite"
    if not db.exists():
        migrate(db)
        with connect(db) as c:
            for f in ("runtime.sql", "evidence.sql"):
                c.executescript((SQL / f).read_text("utf8"))
            c.execute("insert into station_state values('DEMO','ST-03',1,1,'test','{}',null,'READY')")
    owner = Owner(db.with_suffix(".owner"))
    sid = ident()
    eid = ident()
    with transaction(db) as c:
        c.execute(
            "insert into local_session values('DEMO',?,'ST-03',?,?,?,1,1,'RECORDING')",
            (sid, eid, ident(), ident()),
        )
        d = dict(
            actor="picker",
            config="a" * 64,
            t0=tick(),
            recorded_at=utc(now()),
            scan=dict(purpose="SHIPMENT", scan_value="SIM", local_ticket_id=label, unreadable_reason=None),
            gaps=[],
            issues=[],
        )
        c.execute("insert into session_meta values('DEMO',?,?)", (sid, json.dumps(d)))
        row, d = load(c, sid)
        event(c, row, "START", {})

    def hook(name):
        if phase == name and phase in PHASES:
            if os.environ.get("P1_DISPOSABLE_CHILD") != str(path.resolve()):
                raise RuntimeError("child only")
            os._exit(86)

    a = Archive(db, row, d, hook)
    pairs = [Pair(a, v, d["t0"]) for v in ("top", "side")]
    line = Timeline(sid)
    for pair in pairs:
        pair.append(label, line)
    with transaction(db) as c:
        replay(c, sid, "standard")
        row, d = load(c, sid)
        set_tare(c, row, d, dict(packaging_g=180, ice_g=300, other_tare_g=0, tare_record_id=ident()))
        event(c, row, "SEAL", {})
        bump(c, row, "CLOSING")
        store(c, row, d)
        line = Timeline.read(c, sid)
    for pair in pairs:
        pair.append(label, line)
        pair.close(label)
    a.commit()
    owner.close()
    return eid


def run(phase):
    with tempfile.TemporaryDirectory(prefix="p1-cut-") as name:
        root = Path(name).resolve()
        env = dict(os.environ, P1_DISPOSABLE_CHILD=str(root))
        child = subprocess.run([sys.executable, "-m", "tools.recovery_trial", phase], env=env, timeout=35)
        if child.returncode != 86:
            raise RuntimeError(f"wrong exit {child.returncode} at {phase}")
        db = root / "test.sqlite"
        owner = Owner(db.with_suffix(".owner"))
        try:
            issues = recover(db, "new")
            with transaction(db) as c:
                rows = [dict(r) for r in c.execute("select asset_id,state,rel_path from local_asset")]
                state = c.execute("select state from local_session").fetchone()[0]
                transfers = c.execute("select count(*) from transfer").fetchone()[0]
                if (
                    not rows
                    or transfers
                    or state != "QUARANTINED"
                    or not all(
                        (root / r["rel_path"]).exists()
                        or (root / (r["rel_path"] + ".part")).exists()
                        or any(e["asset_id"] == r["asset_id"] for e in issues)
                        for r in rows
                    )
                ):
                    raise RuntimeError("unreconciled")
            return dict(
                phase=phase,
                exit=child.returncode,
                files=rows,
                issues=issues,
                state=state,
                transfers=transfers,
            )
        finally:
            owner.close()


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] in PHASES:
        simulated(Path(os.environ["P1_DISPOSABLE_CHILD"]), sys.argv[1])
    else:
        print(json.dumps([run(k) for k in PHASES]))

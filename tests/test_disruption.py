import pytest

from edge.reconcile import recover
from edge.runtime import transaction
from tools.recovery_trial import PHASES, run, simulated


@pytest.mark.parametrize("phase", PHASES)
def test_D14_abrupt_child_exit(phase):
    r = run(phase)
    assert r["state"] == "QUARANTINED" and not r["transfers"]
    assert any(x["reason"] == "INTERRUPTED" for x in r["issues"])
    if phase == "rename":
        assert any(x["reason"] == "REHASHED_UNSEALED" for x in r["issues"])
    if phase == "write":
        assert any(x["reason"] == "RESIDUAL" for x in r["issues"])


def test_D15_distinct_files_swapped(tmp_path):
    a = simulated(tmp_path)
    b = simulated(tmp_path, label="B")
    db = tmp_path / "test.sqlite"
    with transaction(db) as c:
        x, y = [tmp_path / r[0] for r in c.execute("select rel_path from local_asset where seq=1")]
    mid = tmp_path / "swap.tmp"
    x.rename(mid)
    y.rename(x)
    mid.rename(y)
    issues = recover(db, "new")
    assert {i["evidence_id"] for i in issues if i["reason"] == "CONTENT_MISMATCH"} == {a, b}
    with transaction(db) as c:
        assert (
            c.execute("select count(*) from transfer where frozen=1 and state='QUARANTINED'").fetchone()[0]
            == 2
        )


def test_D15_missing_transfer_and_orphan(tmp_path):
    eid = simulated(tmp_path)
    path = tmp_path / "test.sqlite"
    with transaction(path) as c:
        c.execute("delete from transfer where evidence_id=?", (eid,))
    extra = tmp_path / "recordings" / "unregistered.part"
    extra.write_bytes(b"partial")
    report = recover(path, "restart")
    assert {r["reason"] for r in report} == {"ORPHAN", "REQUEUED"}
    with transaction(path) as c:
        assert c.execute("select state from transfer").fetchone()[0] == "HASHED"
        rel = c.execute("select rel_path from local_asset where seq=1").fetchone()[0]
    (tmp_path / rel).rename(tmp_path / "missing.ts")
    assert any(r["reason"] == "MISSING" for r in recover(path, "new"))
    assert extra.exists()


def test_D15_lease_invalid_after_boot(tmp_path):
    from edge.uploader import Lease

    eid = simulated(tmp_path)
    db = tmp_path / "test.sqlite"
    lease = Lease(db, eid, "test")
    assert recover(db, "restart") == []
    assert not lease.release()
    with transaction(db) as c:
        c.execute("update station_state set boot_id='restart'")
    other = Lease(db, eid, "restart")
    assert other.epoch > lease.epoch and other.release()

from copy import deepcopy

import pytest


def test_D01_seal_visibility_and_missing_original():
    from edge.pilot import config, evaluate, walkthrough

    cfg = config()
    assert cfg["environment"] == "simulation" and not cfg["allow_submission"]
    assert set(cfg["stations"]) == {"ST-03", "RC-02"}
    rows = walkthrough()
    assert len(rows) == 6 and all(r["readable"] and not r["foreign_label"] for r in rows)
    assert {r["lighting"] for r in rows} == {"morning", "evening"}
    assert len(set(r["kind"] for r in rows)) == 3
    assert all(r["elapsed_ms"] > 0 for r in rows)
    assert all(not r["readable"] for r in walkthrough(blocked=True))
    assert all(r["foreign_label"] for r in walkthrough(neighbor=True))
    hold = evaluate(
        "RETURN", [{"role": "SEALED_BOX", "origin": "RETAKE", "at": "2026-12-04T01:03:00Z", "actor": "P2"}]
    )
    assert "SEALED_BOX" in hold["missing"] and not hold["can_submit"]
    assert not evaluate("REFUND_ONLY", [])["missing"]
    assert evaluate("SHIPMENT", [])["missing"]
    with pytest.raises(ValueError):
        evaluate("RETURN", [{"role": "SEALED_BOX", "origin": "RETAKE"}])


def test_D02_replay_and_receipt_tamper(tmp_path):
    from lab.replay import Tape, verify

    tape = Tape()
    for x in tape.steps:
        res = tape.take(x["method"], x["path"], x.get("body"), x["headers"])
        if x["step"] == 18:
            assert (
                res["latest_eval"]["final_risk_score"] == 0
                and res["latest_eval"]["decision"] == "MANUAL_REVIEW"
            )
        if x["step"] == 21:
            assert res["status"] == "PREVIEW_ONLY"
    assert tape.index == 21
    tape = Tape()
    row = tape.steps[0]
    bad = deepcopy(row["body"])
    bad["order_id"] = "NOT-THE-ORDER"
    with pytest.raises(ValueError):
        tape.take("POST", row["path"], bad, row["headers"])
    assert tape.index == 0
    verify(tape.steps)
    r = deepcopy(tape.steps)
    r[6]["response"]["receipt"]["body"]["objects"][0]["bytes"] += 1
    with pytest.raises(ValueError, match="7"):
        verify(r)
    with pytest.raises(ValueError, match="7"):
        verify(tape.steps, b"0" * 32)


def test_D02_devices_are_replayable(tmp_path):
    from edge.pilot import FileCamera, ReplayScale, ReplayScanner

    s = ReplayScanner([b"00", b"81\r\nX\r", b"\n"])
    assert list(s) == ["0081", "X"]
    assert list(ReplayScale())[-1]["weight_g"] == 2280
    (tmp_path / "a").write_bytes(b"original-frame")
    assert list(FileCamera([tmp_path / "a"])) == [b"original-frame"]


def test_D03_edge_backup_upgrade_and_bad_fk(tmp_path):
    import sqlite3

    from edge.db import connect, migrate

    path = tmp_path / "local.db"
    migrate(path, 11)
    with connect(path) as db:
        db.execute("INSERT INTO local_session VALUES('a','s','st','e','t','b',1,1,'SEALED')")
    backup = migrate(path)
    assert backup and backup.is_file()
    with connect(backup) as prev:
        assert prev.execute("pragma user_version").fetchone()[0] == 11
    with connect(path) as db:
        assert db.execute("pragma user_version").fetchone()[0] == 12
        assert db.execute("pragma journal_mode").fetchone()[0] == "wal"
        assert db.execute("pragma synchronous").fetchone()[0] == 2
        assert db.execute("select ticket from local_session").fetchone()[0] == "t"
        assert not db.execute("pragma foreign_key_check").fetchall()
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO sample VALUES('a','other',1,1,1,1,1,1,1,1)")
    assert migrate(path) is None


def test_D03_postgres_live():
    import psycopg

    from lab.cluster import temporary

    with temporary() as admin, psycopg.connect(admin) as c:
        assert c.execute("select inet_server_addr()::text").fetchone()[0].startswith("127.0.0.1")
        assert c.execute("select pg_backend_pid()").fetchone()[0] > 0

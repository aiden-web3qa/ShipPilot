"""PostgreSQL catalog migration, process ownership and recovery on disposable data only."""

import json
import secrets

import psycopg
import pytest

from core.db import fresh_database
from lab.cluster import run, temporary
from pilot import persist_pg as pg
from pilot import persist_pg_schema as schema


def query(owner, text):
    with psycopg.connect(owner) as c:
        return c.execute(text).fetchall()


def test_storage_pg_restart_and_wal_after_immediate_stop(tmp_path):
    folder = tmp_path / "隔离 恢复目录"
    token = secrets.token_hex(32)
    with pg.cluster(folder, token) as owner:
        assert pg.migrate(owner)
        assert not pg.migrate(owner)
        assert pg.verify(owner)["version"] == pg.VERSION == 13
        assert query(
            owner,
            """select current_setting('fsync'),current_setting('synchronous_commit'),
            current_setting('full_page_writes'), current_setting('data_checksums'),
            current_setting('listen_addresses')""",
        ) == [("on", "on", "on", "on", "127.0.0.1")]
        with psycopg.connect(owner) as c:
            c.execute("insert into ship_p1.sale_order values('D','O','p','门店','1',1,now())")
        interrupted = psycopg.connect(owner)
        try:
            interrupted.execute(
                "insert into ship_p1.sale_order values('D','incomplete','p','门店','2',1,now())"
            )
            run("pg_ctl", "-D", folder / "data", "-m", "immediate", "-w", "stop")
        finally:
            interrupted.close()
    assert token not in (folder / "cluster.json").read_text("utf8")
    assert token not in (folder / "server.log").read_text("utf8", errors="replace")
    with pg.cluster(folder, token) as owner:
        assert not pg.migrate(owner)
        assert query(owner, "select order_id from ship_p1.sale_order") == [("O",)]
        assert pg.verify(owner)["rows"] == 1
    assert not (folder / "data" / "postmaster.pid").exists()


def test_storage_pg_live_process_wrong_password_never_stops_owner(tmp_path):
    folder = tmp_path / "live"
    with pg.cluster(folder, "right") as owner:
        with pytest.raises(RuntimeError, match="PG_CLUSTER_LOGIN"), pg.cluster(folder, "wrong"):
            pytest.fail("authentication must fail")
        assert query(owner, "select 1") == [(1,)]
        assert (folder / "data" / "postmaster.pid").is_file()


def test_storage_pg_cluster_marker_must_match_or_stop(tmp_path):
    folder = tmp_path / "id"
    with pg.cluster(folder, "local"):
        pass
    marker = folder / "cluster.json"
    content = json.loads(marker.read_bytes())
    content["system_identifier"] = "not-this-cluster"
    marker.write_text(json.dumps(content), "utf8")
    with pytest.raises(RuntimeError, match="PG_CLUSTER_MISMATCH"), pg.cluster(folder, "local"):
        pytest.fail("must reject foreign cluster")
    assert not (folder / "data" / "postmaster.pid").exists()


@pytest.mark.parametrize("password", ["", "pw\nother", "pw\x00", "pw\r"])
def test_storage_pg_invalid_secret_rejected_without_creating_directory(tmp_path, password):
    folder = tmp_path / "pg"
    with pytest.raises(ValueError, match="PG_SECRET"), pg.cluster(folder, password):
        pytest.fail()
    assert not folder.exists()


@pytest.mark.parametrize(
    "marker,major,error",
    [
        ("", None, "PG_CLUSTER_INCOMPLETE"),
        ("{}", None, "PG_CLUSTER_INCOMPLETE"),
        ("{}", "999", "PG_MAJOR_VERSION"),
    ],
)
def test_storage_pg_partial_directory_never_bootstrapped(tmp_path, marker, major, error):
    existing = tmp_path / "pg/data"
    existing.mkdir(parents=True)
    if marker:
        (existing.parent / "cluster.json").write_text(marker, "utf8")
    if major:
        (existing / "PG_VERSION").write_text(major, "ascii")
    old = existing / "user-record"
    old.write_bytes(b"keep")
    with pytest.raises(RuntimeError, match=error), pg.cluster(existing.parent, "pass"):
        pytest.fail()
    assert old.read_bytes() == b"keep"
    assert not (existing.parent / "server.log").exists()


def test_storage_pg_p1_unversioned_upgrade_keeps_order_and_marks_six_adopted():
    with temporary() as owner:
        fresh_database(owner)
        with psycopg.connect(owner) as c:
            c.execute("insert into ship_p1.sale_order values('D','original','p','s','X',2,now())")
        assert not pg.migrate(owner)
        assert query(owner, "select order_id from ship_p1.sale_order") == [("original",)]
        assert query(owner, "select version from ship_storage.migration where adopted order by 1") == [
            (i,) for i in range(1, 7)
        ]
        assert pg.verify(owner)["rows"] == 1


def test_storage_pg_unrecognized_baseline_is_preserved():
    with temporary() as owner:
        with psycopg.connect(owner) as c:
            c.execute(
                "create schema ship_p1; create table ship_p1.station(id integer); insert into ship_p1.station values(12)"
            )
        with pytest.raises(RuntimeError, match="PG_UNKNOWN_BASELINE"):
            pg.migrate(owner)
        assert query(owner, "select id from ship_p1.station") == [(12,)]
        assert query(owner, "select to_regnamespace('ship_storage')") == [(None,)]


def test_storage_pg_failed_batch_rolls_back_and_versioned_retry(monkeypatch):
    with temporary() as owner:
        scripts = schema._scripts()
        with monkeypatch.context() as m:
            m.setattr(schema, "_scripts", lambda: scripts[:-1] + [scripts[-1] + "\nselect 1/0;"])
            with pytest.raises(RuntimeError, match="PG_MIGRATION_FAILED"):
                pg.migrate(owner)
        assert query(
            owner,
            "select to_regnamespace('ship_p1'),to_regnamespace('ship_storage'),to_regrole('ship_api')",
        ) == [(None, None, None)]
        with monkeypatch.context() as m:
            m.setattr(schema, "VERSION", 6)
            m.setattr(schema, "MIGRATIONS", schema.MIGRATIONS[:6])
            assert pg.migrate(owner)
        with psycopg.connect(owner) as c:
            c.execute("insert into ship_p1.sale_order values('D','saved','p','s','X',2,now())")
        before = query(owner, "select * from ship_storage.migration order by version")
        assert len(before) == 6
        with monkeypatch.context() as m:
            m.setattr(schema, "_scripts", lambda: scripts[:-1] + [scripts[-1] + "\nselect 1/0;"])
            with pytest.raises(RuntimeError, match="PG_MIGRATION_FAILED"):
                pg.migrate(owner)
        assert query(owner, "select * from ship_storage.migration order by version") == before
        assert query(owner, "select to_regclass('ship_p1.p2_task')") == [(None,)]
        assert not pg.migrate(owner)
        after = query(owner, "select * from ship_storage.migration order by version")
        assert len(after) == 13 and after[:6] == before
        assert query(owner, "select order_id from ship_p1.sale_order") == [("saved",)]


def test_storage_pg_script_checksum_checked_before_connect(tmp_path, monkeypatch):
    path = tmp_path / "db/pg"
    path.mkdir(parents=True)
    (path / "001.sql").write_text("select 1;", "utf8")
    monkeypatch.setattr(schema, "ROOT", tmp_path)
    with pytest.raises(RuntimeError, match="PG_MIGRATION_CHANGED: 001"):
        pg.migrate("not a dsn")


@pytest.fixture(scope="module")
def drift_cluster():
    with temporary() as owner:
        assert pg.migrate(owner)
        yield owner


@pytest.mark.parametrize(
    "statement,code",
    [
        ("alter table ship_p1.sale_order add column extra integer", "PG_SCHEMA_DRIFT"),
        ("alter table ship_p1.sale_order disable row level security", "PG_SCHEMA_DRIFT"),
        ("alter table ship_p1.return_case disable trigger all", "PG_SCHEMA_DRIFT"),
        ("grant delete on ship_p1.audit_log to ship_api", "PG_SCHEMA_DRIFT"),
        ("alter role ship_worker login", "PG_SCHEMA_DRIFT"),
        ("grant ship_writer to ship_api", "PG_RUNTIME_ROLE"),
        ("create role lab_api login in role ship_writer", "PG_RUNTIME_ROLE"),
        ("update ship_storage.migration set sha256='bad' where version=2", "PG_MIGRATION_CHANGED"),
        ("delete from ship_storage.migration where version=3", "PG_MIGRATION_CHANGED"),
        (
            "insert into ship_storage.migration values(14,'future','sha','hash',false)",
            "PG_MIGRATION_VERSION",
        ),
    ],
)
def test_storage_pg_changed_layout_or_ledger_fails_closed(drift_cluster, statement, code):
    with psycopg.connect(drift_cluster) as c:
        try:
            c.execute(statement)
            with pytest.raises(RuntimeError, match=code):
                schema.history(c)
        finally:
            c.rollback()
    assert not pg.migrate(drift_cluster)

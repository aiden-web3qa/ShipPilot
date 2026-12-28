"""Round trips across different, isolated PostgreSQL clusters. No source SQL or login is replayed."""

import json
import shutil
from uuid import uuid4

import psycopg
import pytest
from psycopg.rows import dict_row

from core import audit, db, uow
from lab.cluster import temporary
from pilot import persist_pg as pg

BLOB = bytes(range(256)) * 5000
EVAL_ID = "ec38aa19-441f-42bd-8d16-bc52f45a7c03"


def seed(owner):
    with psycopg.connect(owner, row_factory=dict_row) as c:
        db.scope(c, "D")
        c.execute("""
            insert into sale_order values ('D','O','P','门店','1',2,now()),('T2','O','P','门店','1',1,now());
            insert into return_case (tenant_id,return_id,platform,shop_id,external_return_no,order_id,
                kind,status,expected_tracking,reason_code)
                values('D','case','P','门店','R','O','RETURN_REFUND','IN_REVIEW','[]','S1');
            insert into policy (tenant_id,policy_id,kind,body,active_from) values ('D','rule','RISK','{}',now());
            insert into p2_sample_withdrawal (tenant_id,shop_id,batch_id,sample_id)
                values ('D','门店','batch','withdrawn');
            insert into p3_shadow_event(tenant_id,shop_id,topic,resource_id,actor,action)
                values('D','SHOP-A','EVALUATION_ONLY','item','staff','marked');
            create role private_login login;
        """)
        c.execute(
            """insert into evaluation values('D',%s,'case',1,'risk','digest',
            'rule',50,'MANUAL_REVIEW','{}','{}',now())""",
            (EVAL_ID,),
        )
        c.execute("update return_case set latest_eval_id=%s", (EVAL_ID,))
        c.execute(
            """insert into p3_label_frame
                (tenant_id,shop_id,asset_id,source_version,source_hash,original_jpeg,transform_id,
                metadata,authorized) values ('D','SHOP-A','item',1,repeat('0',64),%s,'t','{}',true)""",
            (BLOB,),
        )
        for tenant in ("D", "T2"):
            db.scope(c, tenant)
            audit.append(c, uow.Context(tenant, "staff", str(uuid4())), "ORDER", "O", {"note": "多租户"})
        # A sequence gap can survive a transaction that did not commit.
        for seq in ("audit_log_log_id_seq", "p3_shadow_event_seq_seq"):
            c.execute("select nextval(%s::regclass)", (seq,))


@pytest.fixture(scope="module")
def snapshot(tmp_path_factory):
    folder = tmp_path_factory.mktemp("backup") / "备份 1"
    with temporary() as owner:
        pg.migrate(owner)
        seed(owner)
        summary = pg.verify(owner)
        assert pg.dump(owner, folder) == summary
    return folder


def test_storage_pg_copy_joins_audit_sequences_binary_and_no_logins(snapshot):
    with temporary() as owner:
        pg.migrate(owner)
        manifest = json.loads((snapshot / "pg.json").read_bytes())
        assert pg.restore(owner, snapshot) == manifest["summary"] == pg.verify(owner)
        with psycopg.connect(owner, row_factory=dict_row) as c:
            db.scope(c, "D")
            assert c.execute("select to_regrole('private_login') as login").fetchall() == [dict(login=None)]
            assert c.execute("select tenant_id,source_version from sale_order order by 1").fetchall() == [
                dict(tenant_id="D", source_version=2),
                dict(tenant_id="T2", source_version=1),
            ]
            assert c.execute("""select eval_id::text as link from return_case r join evaluation e
                on r.latest_eval_id=e.eval_id and e.return_id=r.return_id""").fetchall() == [
                dict(link=EVAL_ID)
            ]
            assert c.execute("select original_jpeg from p3_label_frame").fetchall() == [
                dict(original_jpeg=BLOB)
            ]
            assert c.execute("select sample_id from p2_sample_withdrawal").fetchall() == [
                dict(sample_id="withdrawn")
            ]
            assert c.execute("select nextval('p3_shadow_event_seq_seq') as n").fetchall() == [dict(n=3)]
            assert audit.append(c, uow.Context("D", "staff", str(uuid4())), "ORDER", "O", {}) == 2
            assert c.execute("select max(log_id) as n from audit_log").fetchall() == [dict(n=4)]
        assert pg.verify(owner)["rows"] == manifest["summary"]["rows"] + 2
        with pytest.raises(RuntimeError, match="PG_RESTORE_NOT_EMPTY"):
            pg.restore(owner, snapshot)


@pytest.fixture(scope="module")
def empty():
    with temporary() as owner:
        assert pg.migrate(owner)
        yield owner


@pytest.mark.parametrize(
    "issue,error",
    [
        ("extra", "FILES"),
        ("missing", "FILES"),
        ("version", "SCHEMA"),
        ("major", "SCHEMA"),
        ("ledger", "SCHEMA"),
        ("format", "FORMAT"),
        ("tables", "CATALOG"),
        ("columns", "COLUMNS"),
        ("count", "COUNT"),
        ("blob", "HASH"),
        ("size", "HASH"),
        ("sequence", "SEQUENCE"),
        ("rewind", "PG_SEQUENCE_BEHIND"),
        ("summary", "SUMMARY"),
        ("broken", "PG_RESTORE_FAILED"),
    ],
)
def test_storage_pg_invalid_copy_leaves_no_rows_or_advanced_sequences(
    snapshot, tmp_path, empty, issue, error
):
    folder = tmp_path / "test"
    shutil.copytree(snapshot, folder)
    manifest = folder / "pg.json"
    data = json.loads(manifest.read_bytes())
    entry = data["tables"]["p3_label_frame"]
    match issue:
        case "extra":
            (folder / "extra.sql").touch()
        case "missing":
            (folder / "station.bin").unlink()
        case "version":
            data["format"] = "2"
        case "major":
            data["major"] += 1
        case "ledger":
            data["migrations"][-1][2] = "modified"
        case "format":
            data["unexpected"] = True
        case "tables":
            data["tables"].pop("audit_log")
        case "columns":
            entry["columns"][0] = "unexpected"
        case "count":
            entry["rows"] += 1
        case "blob":
            path = folder / "p3_label_frame.bin"
            raw = path.read_bytes()
            path.write_bytes(raw.replace(BLOB, BLOB[::-1]))
        case "size":
            entry["size"] -= 1
        case "sequence" | "rewind":
            data["sequences"]["ship_p1.audit_log_log_id_seq"] = 0 if issue == "sequence" else 1
        case "summary":
            data["summary"]["rows"] += 1
    manifest.write_text("[" if issue == "broken" else json.dumps(data), "utf8")
    with pytest.raises(RuntimeError, match=error if error.startswith("PG_") else "PG_BACKUP_" + error):
        pg.restore(empty, folder)
    assert pg.verify(empty)["rows"] == 0
    with psycopg.connect(empty) as c:
        for seq in ("audit_log_log_id_seq", "p3_shadow_event_seq_seq"):
            assert c.execute("select last_value,is_called from ship_p1." + seq).fetchone() == (1, False)


def test_storage_pg_dump_refuses_nonempty_destination(empty, tmp_path):
    marker = tmp_path / "my-file"
    marker.write_bytes(b"unchanged")
    with pytest.raises(RuntimeError, match="PG_DUMP_TARGET"):
        pg.dump(empty, tmp_path)
    assert marker.read_bytes() == b"unchanged"


@pytest.fixture(scope="module")
def damaged():
    with temporary() as owner:
        pg.migrate(owner)
        seed(owner)
        yield owner


@pytest.mark.parametrize(
    "change,code",
    [
        ("update audit_log set action='changed' where tenant_id='T2'", "PG_AUDIT_CHAIN"),
        ("update audit_log set row_hash=repeat('0',64)", "PG_AUDIT_CHAIN"),
        ("delete from audit_log where tenant_id='T2'", "PG_AUDIT_TAIL"),
        ("update chain_head set chain_seq=9", "PG_AUDIT_TAIL"),
        ("alter sequence audit_log_log_id_seq restart with 1", "PG_SEQUENCE_BEHIND"),
    ],
)
def test_storage_pg_source_integrity_includes_all_tenants(damaged, change, code):
    from pilot.persist_pg_data import _inventory

    with psycopg.connect(damaged) as c:
        try:
            c.execute("set local search_path=ship_p1,pg_catalog")
            c.execute(change)
            with pytest.raises(RuntimeError, match=code):
                _inventory(c)
        finally:
            c.rollback()
    assert pg.verify(damaged)["rows"] > 0

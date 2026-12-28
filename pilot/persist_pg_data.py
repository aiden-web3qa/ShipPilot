"""Stream a frozen ship_p1 snapshot. Only load into an already migrated, empty recovery cluster."""

import hashlib
import json
import os
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from core import audit
from phase3.recovery import columns, identities
from pilot import advice_store, dossier_store, sample_store, trade_schema
from pilot.persist_pg_schema import VERSION, history

FORMAT = "ship-pg-copy/1"


def _check(condition, code):
    if not condition:
        raise RuntimeError(code)


def _names(c):
    return [
        r[0]
        for r in c.execute("""select relname from pg_class
              where relnamespace='ship_p1'::regnamespace and relkind='r' order by oid""")
    ]


def _count(c, table):
    return c.execute(sql.SQL("select count(*) from {}").format(sql.Identifier(table))).fetchone()[0]


def _sequences(c):
    nexts = {}
    for table, col, seq in identities(c):
        ident = sql.Identifier(*seq.split("."))
        q = sql.SQL("select last_value+is_called::int from {}").format(ident)
        value = c.execute(q).fetchone()[0]
        q = sql.SQL("select coalesce(max({}),0) from {}").format(sql.Identifier(col), sql.Identifier(table))
        _check(value > c.execute(q).fetchone()[0], "PG_SEQUENCE_BEHIND")
        nexts[seq] = value
    return nexts


def _audit(c):
    # Check all tenants, including a truncated log with an untouched head.
    heads = c.execute("""select tenant_id,chain_id from audit_log
               union select tenant_id,chain_id from chain_head""").fetchall()
    for tenant, chain in heads:
        _check(chain == "main", "PG_AUDIT_CHAIN")
        with c.cursor(row_factory=dict_row) as cur:
            rows = cur.execute(
                """select * from audit_log where tenant_id=%s and chain_id=%s
                              order by chain_seq""",
                (tenant, chain),
            ).fetchall()
        try:
            checked = audit.validate_chain(rows, None, None, tenant)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise RuntimeError("PG_AUDIT_CHAIN") from exc
        head = c.execute(
            "select chain_seq,row_hash from chain_head where tenant_id=%s and chain_id=%s", (tenant, chain)
        ).fetchone()
        _check(head == (len(rows), checked["head"]), "PG_AUDIT_TAIL")


def _inventory(c, *, blank=False):
    changes = history(c)
    _check(len(changes) == VERSION, "PG_PENDING_MIGRATION")
    _audit(c)
    tables = {table: dict(columns=columns(c, table), rows=_count(c, table)) for table in _names(c)}
    has_trade = trade_schema.exists(c)
    if has_trade:
        if not blank:
            trade_schema.reconcile(c)
        for name in trade_schema.TABLES:
            cols = columns(c, "ship_trade." + name)
            count = c.execute(sql.SQL("select count(*) from {}").format(sql.Identifier("ship_trade", name)))
            tables[name] = dict(columns=cols, rows=count.fetchone()[0])
    extra = {}
    for schema, module in (("ship_dossier", dossier_store), ("ship_advice", advice_store), ("ship_samples", sample_store)):
        if not module.exists(c):
            continue
        if not blank:
            module.reconcile(c)
        for name in module.TABLES:
            cols = columns(c, schema + "." + name)
            count = c.execute(sql.SQL("select count(*) from {}").format(sql.Identifier(schema, name)))
            tables[name] = dict(columns=cols, rows=count.fetchone()[0])
        extra[schema.removeprefix("ship_")] = {name: tables[name]["rows"] for name in module.TABLES}
    sequences = _sequences(c)
    summary = dict(
        version=VERSION,
        schema_sha256=changes[-1][-1],
        tables=len(tables),
        rows=sum(t["rows"] for t in tables.values()),
        sequences=len(sequences),
    )
    summary.update(extra)
    if has_trade:
        summary["trade"] = {name: tables[name]["rows"] for name in trade_schema.TABLES}
    return dict(
        format=FORMAT,
        major=c.info.server_version // 10000,
        migrations=[list(v) for v in changes],
        tables=tables,
        sequences=sequences,
        summary=summary,
    )


def verify(owner: str) -> dict:
    with psycopg.connect(owner) as c:
        c.execute("set transaction isolation level repeatable read, read only")
        return _inventory(c)["summary"]


def _schema(name):
    for schema, tables in (
        ("ship_samples", sample_store.TABLES),
        ("ship_advice", advice_store.TABLES),
        ("ship_dossier", dossier_store.TABLES),
        ("ship_trade", trade_schema.TABLES),
    ):
        if name in tables:
            return schema
    return "ship_p1"


def _cmd(table, cols, export):
    return sql.SQL("COPY {} ({}) {} (FORMAT BINARY)").format(
        sql.Identifier(_schema(table), table),
        sql.SQL(",").join(map(sql.Identifier, cols)),
        sql.SQL("TO STDOUT" if export else "FROM STDIN"),
    )


def _flush(f):
    f.flush()
    os.fsync(f.fileno())


def dump(owner: str, dest: Path) -> dict:
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    _check(not dest.is_symlink() and not dest.is_junction() and not any(dest.iterdir()), "PG_DUMP_TARGET")
    with psycopg.connect(owner) as c:
        c.execute("set transaction isolation level repeatable read, read only")
        manifest = _inventory(c)
        for name, entry in manifest["tables"].items():
            digest = hashlib.sha256()
            with (
                (dest / (name + ".bin")).open("xb") as f,
                c.cursor().copy(_cmd(name, entry["columns"], True)) as cp,
            ):
                for block in cp:
                    digest.update(block)
                    f.write(block)
                _flush(f)
                entry.update(size=f.tell(), sha256=digest.hexdigest())
        with (dest / "pg.json").open("x", encoding="utf8") as out:
            json.dump(manifest, out, sort_keys=True)
            _flush(out)
        return manifest["summary"]


def _read(src, expected):
    _check(src.is_dir() and not src.is_symlink() and not src.is_junction(), "PG_BACKUP_PATH")
    allowed = {name + ".bin" for name in expected["tables"]} | {"pg.json"}
    found = list(src.iterdir())
    _check(
        {p.name for p in found} == allowed and all(p.is_file() and not p.is_symlink() for p in found),
        "PG_BACKUP_FILES",
    )
    manifest = json.loads((src / "pg.json").read_bytes())
    _check(isinstance(manifest, dict) and manifest.keys() == expected.keys(), "PG_BACKUP_FORMAT")
    for key in ("format", "major", "migrations"):
        _check(manifest[key] == expected[key], "PG_BACKUP_SCHEMA")
    for key in ("tables", "sequences"):
        _check(manifest[key].keys() == expected[key].keys(), "PG_BACKUP_CATALOG")
    return manifest


def restore(owner: str, src: Path) -> dict:
    src = Path(src)
    try:
        with psycopg.connect(owner) as c:
            c.execute("set local lock_timeout='8s'")
            c.execute("set local search_path=ship_p1,pg_catalog")
            tables = _names(c)
            c.execute(
                sql.SQL("lock table {} in access exclusive mode").format(
                    sql.SQL(",").join(map(sql.Identifier, tables))
                )
            )
            _check(not trade_schema.exists(c), "PG_RESTORE_NOT_EMPTY")
            if (src / "trade_config.bin").is_file():
                trade_schema.create(c)
                tables.extend(trade_schema.TABLES)
            _check(not dossier_store.exists(c), "PG_RESTORE_NOT_EMPTY")
            if (src / "dossier_config.bin").is_file():
                dossier_store.create(c, blank=True)
                tables.extend(dossier_store.TABLES)
            _check(not advice_store.exists(c), "PG_RESTORE_NOT_EMPTY")
            if (src / "advice_config.bin").is_file():
                advice_store.create(c, blank=True)
                tables.extend(advice_store.TABLES)
            _check(not sample_store.exists(c), "PG_RESTORE_NOT_EMPTY")
            if (src / "sample_config.bin").is_file():
                sample_store.create(c, blank=True)
                tables.extend(sample_store.TABLES)
            expected = _inventory(c, blank=True)
            _check(
                not expected["summary"]["rows"] and all(v == 1 for v in expected["sequences"].values()),
                "PG_RESTORE_NOT_EMPTY",
            )
            manifest = _read(src, expected)
            # All non-cyclic relationships are installed in parent-before-child DDL order.
            # Keep even the return_case <-> evaluation cycle enforced, deferring only the reverse link.
            c.execute(
                "alter table return_case alter constraint eval_same_case deferrable initially deferred"
            )
            for name in tables:
                cols = expected["tables"][name]["columns"]
                entry = manifest["tables"][name]
                _check(entry["columns"] == cols, "PG_BACKUP_COLUMNS")
                digest = hashlib.sha256()
                with (
                    (src / (name + ".bin")).open("rb") as f,
                    c.cursor().copy(_cmd(name, cols, False)) as cp,
                ):
                    while chunk := f.read(1024 * 1024):
                        digest.update(chunk)
                        cp.write(chunk)
                    _check(
                        entry["sha256"] == digest.hexdigest() and entry["size"] == f.tell(),
                        "PG_BACKUP_HASH",
                    )
                if _schema(name) != "ship_p1":
                    schema = _schema(name)
                    count = c.execute(
                        sql.SQL("select count(*) from {}").format(sql.Identifier(schema, name))
                    )
                    _check(count.fetchone()[0] == entry["rows"], "PG_BACKUP_COUNT")
                else:
                    _check(_count(c, name) == entry["rows"], "PG_BACKUP_COUNT")
            c.execute("set constraints all immediate")
            c.execute("alter table return_case alter constraint eval_same_case not deferrable")
            for seq in expected["sequences"]:
                value = manifest["sequences"][seq]
                _check(type(value) is int and 1 <= value < 2**63, "PG_BACKUP_SEQUENCE")
                # ALTER ... RESTART participates in rollback. setval() would leak a failed restore.
                c.execute(
                    sql.SQL("alter sequence {} restart with {}").format(
                        sql.Identifier(*seq.split(".")), sql.Literal(value)
                    )
                )
            restored = _inventory(c)
            _check(restored["summary"] == manifest["summary"], "PG_BACKUP_SUMMARY")
            return restored["summary"]
    except (psycopg.Error, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise RuntimeError("PG_RESTORE_FAILED") from exc

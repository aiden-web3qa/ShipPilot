"""Only packaged, fingerprinted migrations may run. Adopt unversioned baselines after catalog comparison."""

import json
import re
from hashlib import sha256

import psycopg

from core.db import ROOT
from lab.cluster import temporary

MIGRATIONS = (
    ("001", "629c3b34b0c4ba47d6286d48c85871837fb659b1b1dbabdefd514b272fb0689c"),
    ("002", "21ace33affd31990e6eef4134db7dad4d690c5b9ce1e3bb8d1517ba3fbd7d3be"),
    ("003", "289758b3485a1a3c9f7dffe748b12063df7ce06c82917eb0102fdb7f9a5f688c"),
    ("004", "c8d585530c886375799892b69f8a2083dd22f7d88b3295568db16910d796b767"),
    ("005", "538fb088088b1f30e96b0d473539acc74e8a85644a3883ec50e34de176f30110"),
    ("006", "ea3574a3096ba1a77d839d3d22e0418a93eb837ea34f15057943cf6763e63fd6"),
    ("p2_tasks", "ac3d365fecdaaee6f2eaf235c0756a701ed832add7f3c3ff277d7160e0cbf2e1"),
    ("p2_relations", "0ca0e6cc7664e56f271789e0274c99dd1bb5252a8c69a1f1b380fe65fb243233"),
    ("p2_vision", "d2187828c121799e1f7c091e440264e4bbeab98193cdab7c7eb576b181997149"),
    ("p3_labels", "b68e745778267f52f1c8d5e4b695f88208d0fe4529c5f6c78ad3b93261099dd7"),
    ("p3_shadow", "0b4901a8c17b2d6bd825b3c4b2af1d4ffe9d8f5668a05c6e9b2c4dea9bd15313"),
    ("p3_timeproof", "ae24c50be9b80e0ffd35716a5e79efe4e27f1d67fa75f658fa93b644630496c1"),
    ("p3_migration", "1900bfc13d4c1fc944b7575ffd8a425673ce88387338126954f54cf31d52d5ef"),
)
VERSION = len(MIGRATIONS)

# OIDs and sequence positions differ across clusters. Compare names, actual SQL definitions and grants.
CATALOG = (
    """select nspowner::regrole::text,nspacl::text from pg_namespace where nspname='ship_p1'""",
    """select relname,relkind,relrowsecurity,relforcerowsecurity,relacl::text,relowner::regrole::text
   from pg_class where relnamespace='ship_p1'::regnamespace order by relname""",
    """select t.relname,a.attnum,a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,a.attidentity,
     a.attgenerated,a.attacl::text,pg_get_expr(d.adbin,d.adrelid)
   from pg_attribute a join pg_class t on t.oid=a.attrelid
   left join pg_attrdef d on d.adrelid=a.attrelid and d.adnum=a.attnum
   where t.relnamespace='ship_p1'::regnamespace and t.relkind='r' and a.attnum>0 and not a.attisdropped
   order by t.relname,a.attnum""",
    """select conrelid::regclass::text,conname,convalidated,pg_get_constraintdef(oid)
   from pg_constraint where connamespace='ship_p1'::regnamespace order by 1,2""",
    """select indexname,indexdef from pg_indexes where schemaname='ship_p1' order by 1""",
    """select tablename,policyname,permissive,roles::text,cmd,qual,with_check from pg_policies
   where schemaname='ship_p1' order by 1,2""",
    """select proname,proowner::regrole::text,proacl::text,pg_get_functiondef(oid)
   from pg_proc where pronamespace='ship_p1'::regnamespace order by 1,4""",
    """select tgrelid::regclass::text,tgname,tgenabled,pg_get_triggerdef(oid) from pg_trigger
   where not tgisinternal and tgrelid in (select oid from pg_class where relnamespace='ship_p1'::regnamespace)
   order by 1,2""",
    """select tgrelid::regclass::text,tgenabled,count(*) from pg_trigger
   where tgisinternal and tgrelid in (select oid from pg_class where relnamespace='ship_p1'::regnamespace)
   group by 1,2 order by 1,2""",
    """select sequencename,start_value,min_value,max_value,increment_by,cycle,cache_size
   from pg_sequences where schemaname='ship_p1' order by 1""",
    """select rolname,rolsuper,rolbypassrls,rolcreaterole,rolcanlogin,rolcreatedb
   from pg_roles where rolname in ('ship_api','ship_writer','ship_worker','ship_inspector','ship_anchor','ship_shadow')
   order by 1""",
)


def _scripts():
    result = []
    for name, expected in MIGRATIONS:
        raw = (ROOT / "db/pg" / (name + ".sql")).read_text("utf8")
        if sha256(raw.encode()).hexdigest() != expected:
            raise RuntimeError("PG_MIGRATION_CHANGED: " + name)
        # The early lab scripts wrap themselves; keep the whole pending batch in one outer transaction.
        text = re.sub(r"(?m)^(BEGIN|COMMIT);[ \t]*$", "", raw)
        result.append(text)
    return result


def layout(c):
    c.execute("set local search_path=ship_p1,pg_catalog")
    rows = [c.execute(query).fetchall() for query in CATALOG]
    return sha256(json.dumps(rows, default=str, separators=(",", ":")).encode()).hexdigest()


def _reference(known):
    # For old labs with no ledger we do not guess by table names or run unknown SQL.
    with temporary() as dsn, psycopg.connect(dsn) as gold:
        marks = []
        for ddl in _scripts():
            gold.execute("set local search_path=ship_p1,pg_catalog")
            gold.execute(ddl)
            marks.append(layout(gold))
            if marks[-1] == known:
                return marks
    raise RuntimeError("PG_UNKNOWN_BASELINE")


def _runtime_roles(c):
    # Runtime logins are optional until the first successful start, and do not
    # belong in a data export. A changed membership must not survive a restart.
    rows = c.execute("""select r.rolname, r.rolsuper or r.rolbypassrls or r.rolcreaterole
                      or r.rolcreatedb or r.rolreplication or not r.rolinherit or not r.rolcanlogin,
                      array(select p.rolname from pg_auth_members m join pg_roles p on p.oid=m.roleid
                            where m.member=r.oid),
                      exists(select 1 from pg_auth_members m where m.member=r.oid and m.admin_option)
                    from pg_roles r where r.rolname in
                     ('lab_api','lab_worker','lab_shadow','lab_anchor','lab_inspector')""").fetchall()
    for name, unsafe, parents, admin in rows:
        if unsafe or admin or parents != ["ship_" + name[4:]]:
            raise RuntimeError("PG_RUNTIME_ROLE")
    if c.execute("""select 1 from pg_auth_members m join pg_roles r on r.oid=m.member
                    where r.rolname in ('ship_api','ship_worker','ship_writer','ship_inspector',
                                        'ship_shadow','ship_anchor')""").fetchone():
        raise RuntimeError("PG_RUNTIME_ROLE")


def history(c):
    _runtime_roles(c)
    rows = c.execute(
        "select version,script,sha256,layout from ship_storage.migration order by version"
    ).fetchall()
    if not rows or len(rows) > VERSION:
        raise RuntimeError("PG_MIGRATION_VERSION")
    expected = [(i, n, h) for i, (n, h) in enumerate(MIGRATIONS[: len(rows)], 1)]
    if [row[:3] for row in rows] != expected:
        raise RuntimeError("PG_MIGRATION_CHANGED")
    if rows[-1][3] != layout(c):
        raise RuntimeError("PG_SCHEMA_DRIFT")
    return rows


def migrate(owner: str) -> bool:
    """First installation returns true. Upgrades never trigger application reseeding."""
    scripts = _scripts()
    try:
        with psycopg.connect(owner) as c:
            c.execute("set local lock_timeout='10s'")
            c.execute("select pg_advisory_xact_lock(580223,7)")
            state = c.execute("""select to_regnamespace('ship_p1') is not null,
                         to_regnamespace('ship_storage') is not null""").fetchone()
            if state is None:
                raise RuntimeError("PG_CATALOG_UNAVAILABLE")
            existing, recorded = state
            if recorded:
                current = len(history(c))
                marks: list[str] = []
            else:
                marks = _reference(layout(c)) if existing else []
                current = 0
                c.execute("""create schema ship_storage;
                    revoke all on schema ship_storage from public;
                    create table ship_storage.migration(
                     version integer primary key,script text unique not null,sha256 text not null,
                     layout text not null,adopted boolean not null, applied_at timestamptz not null default clock_timestamp())""")
            for index in range(current, VERSION):
                adopted = index < len(marks)
                if adopted:
                    signature = marks[index]
                else:
                    c.execute("set local search_path=ship_p1,pg_catalog")
                    c.execute(scripts[index])
                    signature = layout(c)
                c.execute(
                    """insert into ship_storage.migration(version,script,sha256,layout,adopted)
                          values (%s,%s,%s,%s,%s)""",
                    (index + 1, *MIGRATIONS[index], signature, adopted),
                )
            history(c)
            return not existing
    except psycopg.Error as exc:
        raise RuntimeError("PG_MIGRATION_FAILED") from exc

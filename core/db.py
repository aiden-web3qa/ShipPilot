from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

ROOT = Path(__file__).resolve().parents[1]


def fresh_database(migration_dsn: str):
    """One-time bootstrap. Runtime roles have no DDL. Never silently upgrade a live database."""
    with psycopg.connect(migration_dsn, autocommit=True) as c:
        existing = c.execute("select to_regnamespace('ship_p1')").fetchone()
        if existing and existing[0]:
            raise RuntimeError("ship_p1 already present; use an empty lab")
        for f in ("001.sql", "002.sql", "003.sql", "004.sql", "005.sql", "006.sql"):
            c.execute((ROOT / "db/pg" / f).read_text("utf8"))


def scope(c, tenant):
    if not tenant:
        raise ValueError("empty tenant")
    c.execute("SET LOCAL search_path=ship_p1,pg_catalog")
    c.execute("SET LOCAL lock_timeout='5s'")
    c.execute("SELECT set_config('app.tenant_id',%s,true)", (tenant,))


@contextmanager
def isolated(dsn, tenant, role):
    with psycopg.connect(dsn, row_factory=dict_row) as c:
        validate_runtime(c, role)
        scope(c, tenant)
        yield c


def validate_runtime(c, role):
    caps = c.execute(
        """SELECT rolsuper, rolbypassrls, rolcreaterole,pg_has_role(current_user,%s,'member') AS granted,
                 pg_has_role(current_user,(SELECT nspowner FROM pg_namespace WHERE nspname='ship_p1'),'member') AS owner
                 FROM pg_roles WHERE rolname=current_user""",
        (role,),
    ).fetchone()
    if (
        not caps
        or not caps["granted"]
        or any(caps[k] for k in ("rolsuper", "rolbypassrls", "rolcreaterole", "owner"))
    ):
        raise RuntimeError("unsafe database identity")


class DB:
    def __init__(self, dsn):
        self.pool = ConnectionPool(
            dsn,
            min_size=1,
            max_size=8,
            timeout=8,
            open=False,
            kwargs={"row_factory": dict_row, "autocommit": True},
        )

    def open(self):
        self.pool.open(wait=True, timeout=9)
        try:
            with self.pool.connection() as c:
                validate_runtime(c, "ship_api")
                c.execute("SELECT active FROM ship_p1.parcel LIMIT 0")
        except Exception:
            self.pool.close()
            raise

    @contextmanager
    def transaction(self, tenant):
        with self.pool.connection() as c, c.transaction():
            scope(c, tenant)
            yield c

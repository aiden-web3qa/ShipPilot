"""Local third-stage components are attached only with explicit lab configuration."""

from importlib import import_module
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parents[1]
MODULES = ("labels", "shadow", "timeproof", "migration", "quality")


def install(env):
    env.app.state.third = True
    env.third_modules = []
    for name in MODULES:
        m = import_module("phase3." + name)
        ddl = ROOT / "db/pg" / ("p3_" + name + ".sql")
        if name != "quality" and not getattr(env, "persistent", False):
            with psycopg.connect(env.owner) as c:
                c.execute("set local search_path=ship_p1,pg_catalog")
                c.execute(ddl.read_text("utf8"))
        m.install(env)
        env.third_modules.append(name)

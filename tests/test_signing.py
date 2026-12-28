from uuid import uuid4

import psycopg


def test_D04_shift_signs_before_transaction_and_rechecks_scopes(env, http, monkeypatch):
    class TestSigner:
        def sign(self, data):
            with psycopg.connect(env.owner) as c:
                assert not c.execute(
                    "select 1 from pg_stat_activity where usename='lab_api' and xact_start is not null"
                ).fetchone()
                c.execute(
                    "update ship_p1.role_scope set revoked_at=clock_timestamp() where actor_id='picker'"
                )
            return env.ticket_sign.sign(data)

    monkeypatch.setattr(env.deps, "signer", TestSigner())
    with psycopg.connect(env.owner, autocommit=True) as c:
        before = c.execute("select count(*) from ship_p1.shift_ticket").fetchone()
        try:
            r = http.post(
                "/v1/shifts", json=env.shift_body(), headers=env.headers("picker", str(uuid4()), "ST-03")
            )
            assert r.status_code == 403
            assert c.execute("select count(*) from ship_p1.shift_ticket").fetchone() == before
        finally:
            c.execute("update ship_p1.role_scope set revoked_at=null where actor_id='picker'")

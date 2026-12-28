from uuid import uuid4

import psycopg

from core.uow import Context
from tests.test_permissions import shift


def test_D04_retry_does_not_require_resigning(env, http, monkeypatch):
    headers = env.headers("picker", str(uuid4()), "ST-03")
    data = env.shift_body()
    first = http.post("/v1/shifts", json=data, headers=headers)
    assert first.status_code == 201

    class Down:
        def sign(self, data):
            raise OSError("unreachable")

    monkeypatch.setattr(env.deps, "signer", Down())
    second = http.post("/v1/shifts", json=data, headers=headers)
    assert second.status_code == 201 and second.json() == first.json()
    new = http.post("/v1/shifts", json=data, headers=env.headers("picker", str(uuid4()), "ST-03"))
    assert new.status_code == 503 and new.json()["retryable"]


def test_D04_restore_online_revokes_cached_access_once_scope_lost(env, http):
    shift(env, http)
    h = env.headers("picker", None, "ST-03")
    ctx = Context("DEMO", "picker", str(uuid4()), "ST-03")
    with psycopg.connect(env.owner, autocommit=True) as c:
        c.execute("update ship_p1.role_scope set revoked_at=clock_timestamp() where actor_id='picker'")
        try:
            assert http.get("/edge/v1/station", headers=h).status_code == 403
            assert env.local.offline(ctx, "ST-03")["state"] == "UNREADY"
        finally:
            c.execute("update ship_p1.role_scope set revoked_at=null where actor_id='picker'")

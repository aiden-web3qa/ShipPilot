from types import SimpleNamespace
from uuid import uuid4

import pytest


def test_D01_walk_scenarios(env, http):
    h = {"X-Lab-Key": env.session}
    assert http.get("/lab/state", headers=h).is_success
    assert http.get("/lab/state", headers={**h, "Origin": "https://unknown.invalid"}).status_code == 403
    w = http.get("/lab/walk?blocked=true&neighbor=true&retake=true", headers=h).json()
    assert w["shortest"] == 38700 + 1800 - 1000 and w["longest"] == 66500
    assert w["missing"] == ["SEALED_BOX"]
    assert all(x["foreign_label"] and not x["readable"] for x in w["rows"])


def test_D04_no_unverified_certs(env):
    from core.common import Problem
    from core.identity import Identity

    auth = Identity(env.user_sign.public_key(), "urn:lab", "ship")
    req = SimpleNamespace(
        scope={"extensions": {"tls": {"client_cert_error": "bad issuer", "client_cert_chain": [b"mock"]}}},
        headers={},
    )
    with pytest.raises(Problem):
        auth.verify(req, "bad", device_only=True)


def test_D04_cached_state_expiry_and_reboot(env, http):
    from core.uow import Context
    from edge.status import StationState
    from tests.test_permissions import shift

    ctx = Context("DEMO", "picker", str(uuid4()), "ST-03")
    shift(env, http)
    local = env.local
    off = local.offline(ctx, "ST-03")
    assert off["state"] == "READY" and not off["online"]
    assert local.offline(ctx, "ST-03", advance_ms=7200001)["state"] == "UNREADY"
    other = StationState(env.edge, str(uuid4()), env.ticket_key, env.config_hash)
    assert other.offline(ctx, "ST-03")["state"] == "UNREADY"
    assert local.offline(Context("DEMO", "new", str(uuid4()), "ST-03"), "ST-03")["state"] == "UNREADY"

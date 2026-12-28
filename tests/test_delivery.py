import pytest

from lab.replay import read
from tests.test_service import key


def test_D16_unclaimed_denied_bad_digest(env, http):
    b = read("09")["unclaimed"]
    r = http.post(
        "/v1/evidence",
        json=dict(b, manifest_sha256="a" * 64),
        headers=env.headers("receiver", key(), "RC-02"),
    )
    assert r.status_code == 422 and r.json()["code"] == "MANIFEST_MISMATCH"


def test_D17_sizing():
    from core.common import Problem
    from core.storage import plan

    assert plan(123)[0] == "SINGLE"
    assert plan(33554433) == ("MULTIPART", 16777216, 3)
    with pytest.raises(Problem):
        plan(10**19)

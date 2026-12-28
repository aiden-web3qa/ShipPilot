import base64
from copy import deepcopy

import pytest
import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from core.common import Problem
from lab.replay import read


def test_D13_frame_clock_before_delay():
    from edge.media.timeline import Timeline, at, clock

    timeline = Timeline("session1")
    timeline.add(1090, "DYNAMIC", 200)
    timeline.add(1300, "LOCK", 2280)
    timeline.add(1500, "LOST")
    c = clock("top", 1000, -90, 1, 90000)
    assert at(c, 8910) == 1100
    assert timeline.value("session1", at(c, 8910)) == ("DYNAMIC", 200)
    assert timeline.value("session1", 1300) == ("LOCK", 2280)
    assert timeline.value("session1", 1501) == ("LOST", None)
    assert timeline.value("session2", 1450) == ("WAIT", None)
    assert at(clock("side", 2100, 0, 1, 1000), 5) == 2105


def test_D14_canonical_immutable_order():
    from edge.manifest import canonical

    m = deepcopy(read("02")["exchanges"][1]["body"]["manifest"])
    assert canonical(m) == rfc8785.dumps(m)
    m["assets"].append(dict(m["assets"][0], seq=2))
    with pytest.raises(Problem):
        canonical(m)
    m["assets"][1]["asset_id"] = m["session_id"]
    canonical(m)
    m["assets"].reverse()
    with pytest.raises(Problem):
        canonical(m)


@pytest.mark.parametrize(
    "used,want", [(60, "NORMAL"), (70, "CLEAR_PREVIEW"), (85, "REQUEST_RELEASE"), (95, "STOP")]
)
def test_D15_capacity_bands(used, want):
    from edge.capacity import budget

    assert budget(1000, (100 - used) * 10, 30, 10)["action"] == want
    assert budget(1000, 500, 500, 10)["action"] == "STOP"


@pytest.mark.parametrize("reg,receipt", [(2, 7), (9, 14)])
def test_D18_fixture_reverification(reg, receipt):
    from edge.verify import verify

    data = read("02")["exchanges"]
    rec = data[receipt - 1]["response"]["receipt"]
    man = data[reg - 1]["body"]["manifest"]
    k = read("08")
    keys = {k["key_id"]: Ed25519PublicKey.from_public_bytes(base64.b64decode(k["public_key_b64"]))}
    objects = rec["body"]["objects"]
    assert verify(rec, man, "DEMO", objects, keys)
    for field in ["bytes", "received_at", "key_id"]:
        bad = deepcopy(rec)
        if field == "bytes":
            bad["body"]["objects"][0]["bytes"] += 1
        else:
            bad["body"][field] = "2026-12-30T00:00:00Z"
        with pytest.raises(Problem):
            verify(bad, man, "DEMO", objects, keys)
    with pytest.raises(Problem):
        verify(rec, man, "DEMO", [dict(objects[0], version_id="other")], keys)
    with pytest.raises(Problem):
        verify(rec, man, "DEMO", objects, {})

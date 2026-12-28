"""End-to-end HTTPS block replay and loss of the committed final response."""

import base64
import io
from hashlib import sha256
from uuid import uuid4

import av
import pytest

from core.common import Problem
from pilot import net_hub as hub
from pilot import net_media as media
from pilot import net_node as node
from pilot import net_wire as wire
from tests.hub_process import local, process


def test_network_resumes_media_without_regenerating_or_resigning(tmp_path, monkeypatch):
    server, device = tmp_path / "hub", tmp_path / "node"
    invite = tmp_path / "invitation.json"
    local(server)
    actual = wire._call
    acks = []
    writes = []

    def interrupt(config, route, token, data):
        result = actual(config, route, token, data)
        packet = data["data"]
        if route == "/v1/block" and packet["chunk"] and packet["view"] == "top":
            writes.append(packet["offset"])
            if len(writes) == 1:
                raise Problem(503, "NET_OFFLINE")
        if route == "/v1/sync" and result.get("receipt"):
            acks.append(result["receipt"])
            if len(acks) == 1:
                raise Problem(503, "NET_OFFLINE")
        return result

    with process("server", server):
        hub.issue(server, "ST-03", invite)
        wire.enroll(device, invite)
        with node.station(device) as unit:
            unit.sync()
            hub.board(
                server,
                "lead",
                dict(
                    id=uuid4().hex,
                    action="assign",
                    station="ST-03",
                    revision=hub.board(server)["revision"],
                    parcel="LINK-MEDIA-1",
                ),
            )
            unit.sync()
            unit.act("start")
            unit.sync()
            unit.act("finish")
            monkeypatch.setattr(wire, "_call", interrupt)
            with pytest.raises(Problem, match="NET_OFFLINE"):
                unit.sync()
            assert unit.status()["pending"] == 1
        with hub.transaction(server) as db:
            assert db.execute("select length(raw) from hub_clip").fetchone()[0] == media.BLOCK
            assert not db.execute("select 1 from net_upload where op='finish'").fetchone()
        with node.station(device) as unit:
            with pytest.raises(Problem, match="NET_OFFLINE"):
                unit.sync()
            assert unit.status()["pending"] == 1
        assert writes[:2] == [0, media.BLOCK]
        with node.station(device) as unit:
            confirmed = unit.sync()
            assert not confirmed["pending"] and confirmed["last_receipt"] == acks[0]
        assert len(acks) == 2 and acks[0] == acks[1] and writes.count(0) == 1
    with hub.transaction(server) as c:
        result = hub.verify(c, acks[0])
        export = tmp_path / "screens"
        media.export(c, result, export)
        for view in media.VIEWS:
            raw = (export / (view + ".mp4")).read_bytes()
            assert sha256(raw).hexdigest() == result["media"][view]["sha256"]
            with av.open(io.BytesIO(raw), "r", format="mp4") as stream:
                assert "LINK-MEDIA-1" in stream.metadata["title"]
                assert stream.metadata["title"].endswith(view)
                assert len(list(stream.decode(video=0))) == 30
        with pytest.raises(Problem, match="NET_DIRECTORY"):
            media.export(c, result, export)
        assert c.execute("select count(*) from net_upload where op='finish'").fetchone()[0] == 1
        c.execute("update hub_clip set raw=? where view='top'", (b"damaged",))
        with pytest.raises(Problem, match="NET_MEDIA"):
            hub.verify(c, acks[0])


@pytest.fixture
def capturing(tmp_path):
    home = tmp_path / "central"
    local(home)
    with hub.transaction(home) as c:
        station, device = "ST-03", uuid4().hex
        t = hub.seconds()
        hub.store.bind(c, station, device, t)
        hub.store.fixture_pulse(c, station, t)
        job = hub.store.action(
            c,
            "lead",
            dict(
                id=uuid4().hex,
                action="assign",
                station=station,
                parcel="TEST-1",
                revision=hub.store.state(c, t)["revision"],
            ),
            t,
        )["jobs"][0]["id"]
        hub.store.sync(c, station, device, dict(seq=1, health="OK", event=None, pending=0), t)
        hub.store.sync(
            c,
            station,
            device,
            dict(
                seq=2,
                health="OK",
                pending=1,
                event=dict(id=uuid4().hex, job=job, op="start", at=t, proof=None),
            ),
            t,
        )
        raw = b"0000ftyp" + b"x" * 64
        block = dict(
            event=uuid4().hex,
            job=job,
            view="top",
            offset=0,
            sha=sha256(raw).hexdigest(),
            size=len(raw),
            chunk=base64.b64encode(raw).decode("ascii"),
        )
        yield c, station, device, block


@pytest.mark.parametrize(
    "fields",
    [
        dict(view="unknown"),
        dict(event="../"),
        dict(job=""),
        dict(extra="1"),
        dict(size=0),
        dict(size=media.LIMIT + 1),
        dict(size=32),
        dict(size=True),
        dict(offset=True),
        dict(offset=-1),
        dict(offset=1),
        dict(chunk="not_base64"),
        dict(sha="0" * 64),
        dict(sha=None),
        dict(chunk="a" * 13000),
    ],
)
def test_reject_invalid_uploads(capturing, fields):
    c, station, device, data = capturing
    with pytest.raises(Problem):
        media.append(c, station, device, data | fields)
    assert not c.execute("select 1 from hub_clip").fetchone()


def test_media_must_belong_to_active_lease_and_both_views(capturing):
    c, station, device, data = capturing
    for st, dev in ((station, uuid4().hex), ("RC-03", device)):
        with pytest.raises(Problem, match="NET_STAGE"):
            media.append(c, st, dev, data)
    media.append(c, station, device, data)
    with pytest.raises(Problem, match="NET_MEDIA"):
        media.manifest(c, data["job"], device, data["event"])
    with pytest.raises(Problem, match="NET_OFFSET"):
        media.append(c, station, device, data)
    with pytest.raises(Problem, match="NET_MEDIA"):
        media.append(c, station, device, data | dict(event=uuid4().hex))
    media.append(c, station, device, data | dict(view="side"))
    with pytest.raises(Problem, match="NET_MEDIA"):
        media.manifest(c, data["job"], device, data["event"])
    media.clear(c, data["job"], uuid4().hex)
    assert c.execute("select count(*) from hub_clip").fetchone()[0] == 2
    media.clear(c, data["job"], device)
    assert not c.execute("select 1 from hub_clip").fetchone()

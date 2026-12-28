"""Decode both network fixture tracks all the way through the final sample."""

from fractions import Fraction
from io import BytesIO

import av
import pytest

from core.common import Problem
from pilot.net_sample import clips

PARCEL = "W" * 40
JOB = "c" * 32
AT = 1800000042


@pytest.fixture(scope="module")
def tracks():
    return {station: clips(station, PARCEL, JOB, AT) for station in ("ST-03", "RC-02")}


def test_net_sample_channels_are_separate_and_repeatable(tracks):
    source = tracks["ST-03"]
    assert set(source) == {"top", "side"}
    assert source["top"] != source["side"]
    assert source == clips("ST-03", PARCEL, JOB, AT)


@pytest.mark.parametrize("station", ["ST-03", "RC-02"])
@pytest.mark.parametrize("view", ["top", "side"])
def test_net_sample_all_presentations_are_decodable_and_sequenced(tracks, station, view):
    raw = tracks[station][view]
    assert type(raw) is bytes and 0 < len(raw) < 256 * 1024 and raw[4:8] == b"ftyp"
    with av.open(BytesIO(raw), "r", format="mp4") as movie:
        assert movie.metadata["title"] == f"SIM {station} {PARCEL} {JOB} {AT} {view}"
        assert len(movie.streams) == len(movie.streams.video) == 1
        stream = movie.streams.video[0]
        assert stream.frames == 30 and stream.average_rate == 10 and movie.duration == 3000000
        assert stream.cctx.name == "h264" and stream.cctx.pix_fmt == "yuv420p"
        frames = list(movie.decode(video=0))
        assert len(frames) == 30
        for i, frame in enumerate(frames):
            assert frame.pts is not None and frame.pts * frame.time_base == Fraction(i, 10)
        assert all((f.width, f.height) == (512, 288) for f in frames)
        serials = {f.to_image().crop((443, 0, 512, 34)).tobytes() for f in frames}
        assert len(serials) == 30


def _scene(raw):
    with av.open(BytesIO(raw), "r", format="mp4") as movie:
        return [f.to_image().crop((0, 34, 512, 230)).convert("L") for f in movie.decode(video=0)]


def _difference(a, b):
    values = zip(a.tobytes(), b.tobytes(), strict=True)
    return sum(abs(x - y) > 35 for x, y in values)


def test_net_sample_camera_content_moves_in_opposite_order_on_return(tracks):
    frames = {key: {view: _scene(raw) for view, raw in pair.items()} for key, pair in tracks.items()}
    for track in frames.values():
        assert _difference(track["top"][12], track["side"][12]) > 15000
    for view in ("top", "side"):
        ship = frames["ST-03"][view]
        returned = frames["RC-02"][view]
        assert _difference(ship[0], ship[-1]) > 1800
        assert _difference(returned[0], returned[-1]) > 1800
        assert _difference(ship[0], returned[-1]) < _difference(ship[0], returned[0])
        assert _difference(ship[-1], returned[0]) < _difference(ship[-1], returned[-1])


@pytest.mark.parametrize(
    "field,value",
    [
        ("station", "ST-05"),
        ("parcel", " "),
        ("parcel", "lowercase"),
        ("parcel", "W" * 41),
        ("job", "A" * 32),
        ("job", "x"),
        ("at", 0),
        ("at", True),
        ("at", 1.5),
    ],
)
def test_net_sample_rejects_unbound_inputs(field, value):
    args: dict = dict(station="ST-03", parcel=PARCEL, job=JOB, at=AT)
    with pytest.raises(Problem, match="FIELDS"):
        clips(**(args | {field: value}))

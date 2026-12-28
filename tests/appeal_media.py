"""Read the exported bytes back. A UI overlay alone cannot satisfy any of these checks."""

import json
import os
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import av
import pytest
from PIL import Image, ImageDraw

from core.common import Problem
from edge.media.capture import Clip
from pilot import appeal_media as am

SPEC = dict(
    ship_g=2450,
    return_g=2100,
    refund_only=False,
    comparable=True,
    positions=[25, 85, 55],
    mask="STANDARD",
    mark="SHIP",
    x=84,
    y=49,
    note="WEIGHT",
    compact=False,
    reference="DFA31EFB",
)
SUMMARY = {"summary.png", "summary.pdf"}
SHIPPING = {"ship.png", "seal.png", "ship.mp4"}
RECEIVING = {"return.png", "return.mp4"}
MASK = (27, 48, 59)


@pytest.fixture(scope="module")
def source():
    return {k: am.demo_video(k) for k in ("ship", "return")}


@pytest.fixture(scope="module")
def built(source):
    return am.render(SPEC, source)


def _open(raw):
    with Image.open(BytesIO(raw)) as im:
        assert im.mode == "RGB" and im.format == "PNG" and not im.info and not im.getexif()
        return im.copy()


def _save(name, out):
    if not (report := os.environ.get("APPEAL_REPORT")):
        return
    target = Path(report) / "media" / name
    target.mkdir(exist_ok=True, parents=True)
    rows = []
    for filename, raw in out.items():
        (target / filename).write_bytes(raw)
        row = dict(name=filename, bytes=len(raw), sha256=sha256(raw).hexdigest())
        if filename.endswith(".mp4"):
            row.update(am.inspect_video(raw))
        elif filename.endswith(".png"):
            row["dimensions"] = _open(raw).size
        rows.append(row)
    (target / "inspection.json").write_text(
        json.dumps(dict(simulated=True, production_open=False, assets=rows), indent=2), "utf8"
    )


def test_M01_raster_pdf_and_summary(built, source):
    assert set(built) == SUMMARY | SHIPPING | RECEIVING
    page = _open(built["summary.png"])
    assert page.size == (1240, 1754)
    assert am.render(SPEC, source) == built
    pdf = built["summary.pdf"]
    assert pdf == am.pdf(built["summary.png"])
    assert pdf.startswith(b"%PDF-") and pdf.endswith(b"%%EOF")
    assert pdf.count(b"/Subtype /Image") == 1 and b"/Count 1" in pdf
    assert all(
        tag not in pdf
        for tag in [
            b"/Font",
            b"/EmbeddedFile",
            b"/Metadata",
            b"/Info",
            b"/Annots",
            b"/JavaScript",
            b"/Thumb",
        ]
    )
    # The only image is a raster of the same page; PDF operators only paint it.
    jpeg = pdf[pdf.index(b"\xff\xd8") : pdf.index(b"\xff\xd9") + 2]
    with Image.open(BytesIO(jpeg)) as embedded:
        assert embedded.size == page.size and not embedded.getexif()
    assert b"/image Do Q" in pdf
    assert all(b"MOCK-PRIVATE" not in raw for raw in built.values())
    _save("complete", built)


@pytest.mark.parametrize("side", ["ship", "return"])
def test_M02_every_video_frame_redacted_at_same_pts(source, built, side):
    raw, derived = source[side], built[side + ".mp4"]
    assert b"MOCK-PRIVATE" in raw and b"MOCK-PRIVATE" not in derived
    assert am.inspect_video(raw) == am.inspect_video(derived) == dict(duration_ms=3000, frames=30)
    with av.open(BytesIO(derived), "r") as c:
        assert len(c.streams) == len(c.streams.video) == 1
        s = c.streams.video[0].cctx
        assert s.name == "h264" and s.pix_fmt == "yuv420p"
        assert "title" not in c.metadata
        frames = list(c.decode(video=0))
    for i, frame in enumerate(frames):
        assert frame.pts is not None and frame.time_base is not None
        assert round(frame.pts * 1000 * frame.time_base) == i * 100
        im = frame.to_image()
        # Probe the edges of the moving label plus header/footer on every frame.
        for pixel in [
            (28, 10),
            (80, 159),
            (114 + i % 16, 54 + i * 3 % 15),
            (186 + i % 16, 93 + i * 3 % 15),
        ]:
            color = im.getpixel(pixel)
            assert isinstance(color, tuple)
            assert max(abs(a - b) for a, b in zip(color, MASK, strict=True)) < 15


def test_M03_locate_and_clean_sibling_images(source, built):
    assert am.locate(source["ship"], [0, 50, 100]) == [
        {"frame": 1, "ms": 0},
        {"frame": 15, "ms": 1400},
        {"frame": 30, "ms": 2900},
    ]
    assert am.locate(source["return"], [55]) == [dict(frame=17, ms=1600)]
    for name in ("ship.png", "seal.png", "return.png"):
        im = _open(built[name])
        assert im.size == (320, 180)
        for x, y in [(10, 19), (102, 55), (120, 120), (222, 100), (20, 167)]:
            assert im.getpixel((x, y)) == MASK
        assert im.getpixel((60, 60)) != MASK
    assert built["ship.png"] != built["seal.png"]
    shifted = am.render(dict(SPEC, positions=[0, 100, 100]), source)
    assert shifted["return.png"] != built["return.png"]
    assert shifted["ship.mp4"] == built["ship.mp4"]


@pytest.mark.parametrize("slot,x,y", [("NONE", 99, 0), ("SEAL", 100, 0), ("RETURN", 0, 100)])
def test_M04_arrow_keeps_clean_originals(built, source, slot, x, y):
    alt = am.render(dict(SPEC, mark=slot, x=x, y=y), source)
    assert all(alt[k] == built[k] for k in SHIPPING | RECEIVING)
    assert all(alt[k] != built[k] for k in SUMMARY)
    left, right = _open(built["summary.png"]), _open(alt["summary.png"])
    for box in [(0, 0, 1240, 802), (0, 803, 626, 1220), (0, 1222, 1240, 1754)]:
        assert left.crop(box).tobytes() == right.crop(box).tobytes()
    assert left.crop((630, 803, 1180, 1215)).tobytes() != right.crop((630, 803, 1180, 1215)).tobytes()


def test_M05_refund_missing_and_noncomparable(source):
    refund = am.render(dict(SPEC, refund_only=True), source)
    absent = am.render(dict(SPEC, return_g=None), {"ship": source["ship"]})
    assert set(refund) == set(absent) == SUMMARY | SHIPPING
    assert refund["summary.png"] != absent["summary.png"]
    assert refund == am.render(dict(SPEC, refund_only=True, return_g=None), {"ship": source["ship"]})
    partial = am.render(dict(SPEC, comparable=False, note="COUNT"), source)
    assert set(partial) == SUMMARY | SHIPPING | RECEIVING
    for output in [refund, absent, partial]:
        page = _open(output["summary.png"])
        assert page.getpixel((205, 1365)) == page.getpixel((205, 1455)) == (236, 241, 241)
    _save("refund", refund)
    _save("missing", absent)


@pytest.mark.parametrize("ship,ret", [(0, 300), (1200, 600), (900, 900), (500, 1000), (0, 0)])
def test_M06_shared_zero_and_true_zero(ship, ret):
    data = am.render(dict(SPEC, ship_g=ship, return_g=ret), {})
    assert set(data) == SUMMARY
    page = _open(data["summary.png"])
    for y, value in [(1365, ship), (1455, ret)]:
        width = sum(page.getpixel((x, y)) != (236, 241, 241) for x in range(183, 863))
        assert width == round(680 * value / max(1, ship, ret))


def test_M07_strict_mask_and_small_profile(source, built):
    small = am.render(dict(SPEC, mask="STRICT", note="SEAL", compact=True), source)
    assert _open(small["summary.png"]).size == (992, 1404)
    assert small["summary.pdf"] == am.pdf(small["summary.png"])
    assert sum(map(len, small.values())) < sum(map(len, built.values()))
    for slot in ("ship", "seal", "return"):
        original, filtered = _open(built[slot + ".png"]), _open(small[slot + ".png"])
        for p in [(15, 92), (88, 69), (60, 45), (252, 130), (300, 80)]:
            assert original.getpixel(p) != MASK and filtered.getpixel(p) == MASK
        assert filtered.getpixel((60, 80)) == original.getpixel((60, 80))
    _save("strict", small)


def test_M08_ts_nonuniform_timeline_and_frame_identity(tmp_path):
    src = tmp_path / "mock.ts"
    times = [0, 12, 19, 781, 935]
    with Clip(src, "top", live=True) as video:
        for seq, t in enumerate(times):
            im = Image.new("RGB", am.SIZE, "#113457")
            ImageDraw.Draw(im).rectangle((44, 50, 74, 85), fill=(180, 20 + 49 * seq, 30))
            video.write(im, t)
    raw = src.read_bytes()
    assert am.locate(raw, [0, 45, 100]) == [
        dict(ms=0, frame=1),
        dict(ms=781, frame=4),
        dict(ms=935, frame=5),
    ]
    result = am.render(dict(SPEC, positions=[45, 100, 60]), {"ship": raw})
    assert _open(result["ship.png"]).getpixel((61, 60))[1] > 145
    with av.open(BytesIO(result["ship.mp4"]), "r") as video:
        pts = []
        for f in video.decode(video=0):
            assert f.pts is not None and f.time_base is not None
            pts.append(round(f.pts * 1000 * f.time_base))
        assert pts == times
    with pytest.raises(Problem, match="APPEAL_VIDEO"):
        am.inspect_video(raw[:-1])


@pytest.mark.parametrize(
    "change",
    [
        {"mask": "NONE"},
        {"positions": [0, -1, 100]},
        {"positions": [0, 0, 101]},
        {"positions": [None, 1, 4]},
        {"positions": [1, 2]},
        {"note": "order_name"},
        {"mark": "<svg>"},
        {"reference": "MOCK-A01"},
        {"ship_g": -1},
        {"return_g": True},
        {"compact": 1},
        {"x": True},
        {"y": 101},
        {"refund_only": 0},
    ],
)
def test_M09_forbid_untrusted_fields(change):
    with pytest.raises(Problem, match="APPEAL_SPEC"):
        am.render(dict(SPEC, **change), {})


@pytest.mark.parametrize(
    "invalid", [b"", b"G" * 188, None, b"0" * 180, b"0000ftyp", b"\x00\x00\x00\x08ftyp"]
)
def test_M10_corrupt_inputs_rejected(invalid):
    with pytest.raises(Problem, match="APPEAL_VIDEO"):
        am.render(SPEC, {"ship": invalid})


def test_M11_truncated_and_trailing_container_rejected(source):
    raw = source["ship"]
    for damaged in [raw[:-1], raw[:150], raw + b"unverified", raw + b"\x00" * 8]:
        with pytest.raises(Problem, match="APPEAL_VIDEO"):
            am.inspect_video(damaged)
    with pytest.raises(Problem, match="APPEAL_POSITION"):
        am.locate(raw, [True])
    with pytest.raises(Problem, match="APPEAL_SPEC"):
        am.render(SPEC, {"path": b"file:///source.ts"})


def test_M13_fractional_grams_use_scale_precision():
    from edge.tare import mg
    from pilot.appeal_render import _gram

    assert _gram(mg(1234.002) - mg(1234.003)) == "-0.001 g"
    assert _gram(mg(1234.002) - mg(0.002)) == "1,234 g"
    assert _gram(mg(1234.1)) == "1,234.1 g"
    assert _gram(mg(0)) == "0 g"
    assert _gram(None) == "待核对"
    assert am.render(dict(SPEC, ship_g=1234.002, return_g=1234.003), {})["summary.png"]
    with pytest.raises(Problem, match="WEIGHT_PRECISION"):
        am.render(dict(SPEC, ship_g=0.1234), {})


def test_M12_duration_and_frame_limit(source, monkeypatch):
    raw = source["ship"]
    with monkeypatch.context() as patch:
        patch.setattr(am, "MAX_SIZE", len(raw) - 1)
        with pytest.raises(Problem, match="APPEAL_VIDEO"):
            am.inspect_video(raw)
    with monkeypatch.context() as patch:
        patch.setattr(am, "MAX_FRAMES", 29)
        with pytest.raises(Problem, match="APPEAL_VIDEO"):
            am.inspect_video(raw)
    with monkeypatch.context() as patch:
        patch.setattr(am, "MAX_DURATION", 2999)
        with pytest.raises(Problem, match="APPEAL_VIDEO"):
            am.inspect_video(raw)

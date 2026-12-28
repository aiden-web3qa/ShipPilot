import pytest


@pytest.mark.parametrize("label", ["A", "B"])
def test_D12_both_views_decode_independent(tmp_path, label):
    from edge.media.capture import record_trial
    from edge.media.probe import ffprobe

    out = record_trial(tmp_path, label, 2, False, frames=6)
    assert out["latency_ms"] >= 0 and out["latency_ms"] <= 1000
    assert len(out["clips"]) == 2
    for clip in out["clips"]:
        assert clip["frames"] == 6 and clip["label"] == label and clip["keyframe"]
        meta = ffprobe(tmp_path / clip["file"])
        assert meta["frames"][0]["key_frame"] == 1 and len(meta["frames"]) == 6


def test_D12_long_gop_copy_guard(tmp_path):
    from edge.media.probe import keyframe_trial

    r = keyframe_trial(tmp_path)
    assert r["after_ms"] > 1000 and 0 < r["before_ms"] < 1000 and not r["allow_copy"]


def test_D09_scanner_disconnect():
    from edge.devices.scanner import Scanner

    s = Scanner()
    assert s.feed(b"00") == []
    s.disconnect()
    assert s.feed(b"0081\r\nA\r\n") == ["0081", "A"]
    with pytest.raises(ValueError):
        s.feed(b"X\x00Y\r\n")

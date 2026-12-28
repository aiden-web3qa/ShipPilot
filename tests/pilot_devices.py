"""H01/H02 synthetic preflight. Never enumerates local hardware."""

import json
import os
from hashlib import sha256
from pathlib import Path

import pytest

from edge.devices.control import CONFIG
from edge.scale.parser import frame
from pilot import devices
from pilot.ports import FRAMES, Chunk, Scene, Simulation


def report(station, scenario):
    folder = Path(os.environ.get("PILOT_REPORT", "artifacts/pilot")) / "devices" / station
    result = devices.run(station, scenario)
    folder.mkdir(exist_ok=True, parents=True)
    (folder / (scenario + ".json")).write_text(
        json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), "utf8"
    )
    assert result["simulated"] and result["station"] == station and result["scenario"] == scenario
    return result


@pytest.mark.parametrize("station", ["ST-03", "RC-02"])
def test_H01_H02_both_stations(station):
    data = report(station, "NORMAL")
    stats = data["metrics"]
    assert data["passed"] and not data["issues"] and stats["h01_passed"] and stats["h02_passed"]
    assert len(stats["trials"]) == 6 and stats["worst_first_ms"] <= 1000
    digests = set()
    for item in stats["trials"]:
        assert list(item["streams"]) == ["top", "side"]
        assert 0 <= item["first_ms"] <= item["flush_ms"]
        for stream in item["streams"].values():
            assert stream["first_decoded"] and stream["frames"] == FRAMES
            assert stream["last_pts"] > stream["first_pts"]
            assert stream["max_gap_ms"] == 100 and not stream["gaps"]
            digests.add(stream["sha256"])
    assert len(digests) == 12
    assert [s["reference_g"] for s in stats["calibration"]] == [500, 500, 2280, 2280, 4800, 4800]
    for reading in stats["calibration"]:
        assert reading["bias_g"] == 0 and reading["lock_ms"] == 900 and reading["samples"] == 10
        assert reading["zero_before"] and reading["zero_after"]
        assert len(reading["trace"]) == 12


def test_H01_identity_beats_port_order():
    data = report("RC-02", "PORT_SWAP")
    mapping = data["metrics"]["devices"]
    assert data["passed"]
    assert mapping["top"] == {"serial": CONFIG["stations"]["RC-02"]["top"], "port": "SIM-P1"}
    assert mapping["side"]["port"] == "SIM-P0"
    data = report("ST-03", "WRONG_DEVICE")
    assert not data["passed"] and not data["metrics"]["trials"] and not data["metrics"]["h01_passed"]
    assert data["metrics"]["devices"]["top"]["port"] is None
    identities = Simulation("ST-03", "NORMAL").enumerate()
    assert not devices.bind("ST-03", (identities[0], *identities[:3]))


@pytest.mark.parametrize(
    "mode,index,view,text",
    [
        ("CAMERA_GAP", 2, "top", "画面间隔"),
        ("FOREIGN_FRAME", 1, "top", "相邻包裹"),
        ("OCCLUDED", 3, "side", "封签遮挡"),
    ],
)
def test_H01_detect_decoded_defect(mode, index, view, text):
    data = report("ST-03", mode)
    assert not data["passed"] and data["metrics"]["h02_passed"]
    item = data["metrics"]["trials"][index]
    stream = item["streams"][view]
    assert item["retake_required"] and text in " ".join(stream["issues"])
    if mode == "CAMERA_GAP":
        assert stream["gaps"] == [[400, 700]] and stream["max_gap_ms"] == 400
    if mode == "FOREIGN_FRAME":
        assert not stream["first_decoded"]


def test_H01_slow_first_frame_is_recorded(monkeypatch, tmp_path):
    source = Simulation("RC-02", "NORMAL")
    ports = devices.bind("RC-02", source.enumerate())
    monkeypatch.setattr(devices, "elapsed", lambda start: 1000.01)
    trial = devices.shoot(tmp_path, ports, source, Scene("RC-02", 4))
    assert trial["first_ms"] > 1000 and trial["retake_required"] and "1 秒" in trial["issues"][0]
    assert trial["streams"]["top"]["frames"] == FRAMES


def test_H01_reopen_trial_from_disk(tmp_path):
    source = Simulation("ST-03", "NORMAL")
    ports = devices.bind("ST-03", source.enumerate())
    case = Scene("ST-03", 0)
    trial = devices.shoot(tmp_path, ports, source, case)
    clip = tmp_path / "0-top.ts"
    assert not trial["issues"]
    assert devices.replay(clip, case, "top") == trial["streams"]["top"]
    # Same A label at the next packaging variant is insufficient to identify the parcel.
    assert "机位或包裹标记不符" in devices.replay(clip, Scene("ST-03", 2), "top")["issues"]
    assert "机位或包裹标记不符" in devices.replay(clip, case, "side")["issues"]
    assert "机位或包裹标记不符" in devices.replay(clip, Scene("RC-02", 0), "top")["issues"]
    assert sha256(clip.read_bytes()).hexdigest() == trial["streams"]["top"]["sha256"]
    if base := os.environ.get("PILOT_REPORT"):
        location = Path(base) / "devices" / "ST-03" / "playback"
        location.mkdir(exist_ok=True, parents=True)
        for view in ("top", "side"):
            sample = location / f"0-{view}.ts"
            sample.write_bytes((tmp_path / sample.name).read_bytes())
            assert devices.replay(sample, case, view) == trial["streams"][view]
        (location / "trial.json").write_text(
            json.dumps(
                dict(simulated=True, station=case.station, case_index=case.index, trial=trial),
                ensure_ascii=False,
                indent=2,
            ),
            "utf8",
        )


@pytest.mark.parametrize("scenario", ["SCALE_DRIFT", "SCALE_DISCONNECT", "SCAN_SPLIT"])
def test_H02_failures(scenario):
    data = report("RC-02", scenario)
    assert data["issues"] and not data["passed"] and not data["metrics"]["h02_passed"]
    reading = data["metrics"]["calibration"][3]
    if scenario == "SCALE_DRIFT":
        assert reading["bias_g"] == 5 and data["metrics"]["h01_passed"]
    elif scenario == "SCALE_DISCONNECT":
        assert reading["epochs"] == 2 and reading["locked_g"] is None
    else:
        assert not data["metrics"]["scanner_ok"] and not data["metrics"]["trials"]


def test_H02_replay_bounds_and_faulty_serial_frames():
    with pytest.raises(ValueError):
        devices.run("not-a-site", "NORMAL")
    with pytest.raises(ValueError):
        devices.run("ST-03", "outside")
    with pytest.raises(ValueError):
        devices.scan((Chunk(1, b"A\r\nB\r\n"),), "A")
    with pytest.raises(ValueError):
        devices.scan((Chunk(1, b"A\r\n"), Chunk(0, b"B")), "A")
    with pytest.raises(ValueError):
        devices.scan((Chunk(0, b"A"),) * 65, "A")
    with pytest.raises(ValueError):
        devices.scan((Chunk(-1, b"A\r\n"),), "A")
    reads = [Chunk(i * 100, frame(i, "0" if i in (0, 11) else "500")) for i in range(12)]
    assert not devices.weigh(reads, 500, False)["issues"]
    for invalid in (
        Chunk(500, frame(4, "500")),
        Chunk(500, frame(5, "500", mode="U")),
        Chunk(500, b"$invalid\r\n"),
    ):
        assert devices.weigh([*reads[:5], invalid, *reads[6:]], 500, False)["issues"]
    assert devices.weigh([*reads[:-1], Chunk(1100, frame(11, "1"))], 500, False)["issues"]
    assert devices.weigh([Chunk(1, frame(0, "1")), *reads[1:]], 500, False)["issues"]

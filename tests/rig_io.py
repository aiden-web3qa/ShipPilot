"""Bench verification of bounded S03/S04 scanner and scale adapter traces."""

import json
import os
import sys
from copy import deepcopy
from pathlib import Path

import pytest

from core.common import Problem, digest
from edge.scale.parser import frame
from pilot import rig_io as io
from pilot.ports import Chunk, Device

ST = "ST-03"
OK = {"NORMAL", "PORT_SWAP", "SCAN_SPLIT", "RETRY"}
STEP = "2280-1"


@pytest.mark.parametrize("station", ["ST-03", "RC-02"])
@pytest.mark.parametrize("fault", io.SCENARIOS)
def test_R02_station_wire_scenarios(station, fault):
    data = io.check(station, fault)
    encoded = json.dumps(data, ensure_ascii=False, allow_nan=False)
    assert "SIM-" + station not in encoded and "Users" not in encoded
    assert digest(json.loads(encoded)) == digest(data)
    assert data["simulated"] and not data["production_open"] and not data["field_signed"]
    assert data["station"] == station and data["scenario"] == fault
    assert data["passed"] == (fault in OK) and bool(data["issues"]) != data["passed"]
    m = data["metrics"]
    assert m["binding_ok"] == (fault != "WRONG_DEVICE")
    if fault in OK:
        assert m["scale_ok"] and m["scanner_ok"] and m["scan_count"] == 1
        assert m["devices"]["scanner"]["port"] == ("SIM-P1" if fault == "PORT_SWAP" else "SIM-P0")
        assert m["worst_lock_ms"] == 900 and m["max_error_g"] == 0
        assert m["mislocks"] == m["unlocked"] == 0
        assert m["retries"] == m["disconnects"] == int(fault == "RETRY")
        assert len(m["calibration"]) == 6
        for row in m["calibration"]:
            assert row["zero_before"] and row["zero_after"] and row["passed"]
            assert row["start_seq"] == 1 and row["end_seq"] == 10
            assert row["trace"][10]["state"] == "LOCK" and row["locked_g"] == row["reference_g"]
            assert row["trace"][0]["state"] == "ZERO" and row["trace"][-1]["state"] == "REMOVED"
            assert row["trace"][0]["unit"] == ("kg" if row["position"] == "中心" else "g")
            assert row["trace"][10]["mono_ms"] - row["trace"][1]["mono_ms"] == 900
    elif fault == "WRONG_DEVICE":
        assert m["attempts"] == [] and m["bytes_received"] == 0 and not m["devices"]
    elif fault.startswith("SCAN_"):
        assert m["scale_ok"] and not m["scanner_ok"]
        assert m["scan_count"] == (2 if fault == "SCAN_STICKY" else 0)
    else:
        assert not m["scale_ok"] and m["scanner_ok"]
        assert len(m["calibration"]) == 6 and sum(a["passed"] for a in m["calibration"]) == 5
        assert not m["calibration"][3]["passed"]
        if fault == "SCALE_DRIFT":
            assert m["max_error_g"] == 5 and m["mislocks"] == 1
        else:
            assert m["unlocked"] == 1 and m["mislocks"] == 0
    if target := os.environ.get("RIG_REPORT"):
        p = Path(target) / "io" / station
        p.mkdir(exist_ok=True, parents=True)
        (p / (fault + ".json")).write_text(encoded + "\n", "utf8")


def normal():
    return io.sample(ST, "NORMAL")


def probe(data):
    return data["probes"][STEP][0]


def change(chunks, index, value):
    t = chunks[2 * index][0]
    chunks[2 * index : 2 * index + 2] = [[t, value[:5].hex()], [t + 2, value[5:].hex()]]


def test_R02_calibration_boundaries_and_exact_kg():
    for offset in (-3, -2, 2, 3):
        data = normal()
        for seq in range(1, 11):
            change(probe(data), seq, frame(seq, str(2280 + offset)))
        report = io.replay(ST, data)
        assert report["passed"] == (abs(offset) <= 2)
        assert report["metrics"]["calibration"][3]["error_g"] == offset


@pytest.mark.parametrize(
    ("mode", "state"),
    [
        ("tare", "HARDWARE_TARE"),
        ("unstable", "UNSTABLE"),
        ("range", "INVALID_FRAME"),
        ("unit", "UNIT_CHANGED"),
        ("negative", "INVALID_FRAME"),
        ("stale", "SEQUENCE"),
        ("no_stable", "UNSTABLE"),
        ("ttl", "TIMING"),
        ("burst", "TIMING"),
    ],
)
def test_R02_unsafe_scale_input_breaks_epoch(mode, state):
    data = normal()
    rows = probe(data)
    if mode == "ttl":
        for row in rows[10:]:
            row[0] += 600
    elif mode == "burst":
        for row in rows[2:22]:
            row[0] = 100
    else:
        bad = {
            "tare": frame(5, "2280", mode="T"),
            "unstable": frame(5, "2280", mode="U"),
            "range": frame(5, "30001"),
            "unit": frame(5, "2.28", "kg"),
            "negative": frame(5, "-1"),
            "stale": frame(4, "2280"),
            "no_stable": frame(5, "2280", mode="?"),
        }
        change(rows, 5, bad[mode])
    result = io.replay(ST, data)
    row = result["metrics"]["calibration"][3]
    assert not result["passed"] and row["locked_g"] is None
    assert (
        row["trace"][-1]["state"] == state
        and row["trace"][-1]["window_epoch"] > row["trace"][0]["window_epoch"]
    )


def test_R02_revoke_preserves_original_lock():
    data = normal()
    probe(data)[-2:] = [[i * 100, frame(i, "2300").hex()] for i in (11, 12, 13)]
    row = io.replay(ST, data)["metrics"]["calibration"][3]
    assert not row["passed"] and row["locked_g"] == 2280 and not row["zero_after"]
    assert row["trace"][-1]["state"] == "REVOKE"


def test_R02_crc_retry_only_accepts_full_probe():
    data = io.sample(ST, "BAD_CRC")
    data["probes"][STEP].append(probe(normal()))
    report = io.replay(ST, data)
    retry = report["metrics"]["attempts"][4:6]
    assert report["passed"] and report["metrics"]["retries"] == 1
    assert retry[0]["trace"][-1]["state"] == "CRC" and not retry[0]["passed"]
    assert retry[1]["passed"] and retry[1]["epoch"] == retry[0]["epoch"] + 1
    data["probes"][STEP][1] = probe(normal())[12:]
    assert not io.replay(ST, data)["passed"]


def test_R02_partial_scanner_and_ambiguous_tail():
    data = io.sample(ST, "SCAN_SPLIT")
    data["probes"]["scan"][0][-1][0] = 151
    assert "超时" in io.replay(ST, data)["issues"][0]
    data = normal()
    data["probes"]["scan"][0].append([2, "41"])
    assert not io.replay(ST, data)["metrics"]["scanner_ok"]
    data["probes"]["scan"][0] = [[1, b"PRIVATE-ORDER-NUMBER\r\n".hex()]]
    result = io.replay(ST, data)
    assert not result["passed"] and "PRIVATE-ORDER-NUMBER" not in json.dumps(result)


def test_R02_exclusive_device_rebind_after_disconnect():
    class Driver(io.Replay):
        enumerated = 0

        def enumerate(self, timeout_ms):
            self.enumerated += 1
            if self.enumerated > 1:
                return self.devices[0], Device("OTHER", "scale", "SIM-P1")
            return self.devices

    driver = Driver(ST, io.sample(ST, "RETRY"))
    result = io.evaluate(ST, driver, retry=True)
    assert not result["passed"] and not result["metrics"]["binding_ok"]
    assert driver.enumerated == 2 and len(result["metrics"]["attempts"]) == 1


def test_R02_timeout_io_and_metadata_redaction():
    class Driver(io.Replay):
        def read(self, device, step, timeout_ms):
            assert 0 < timeout_ms <= io.DEADLINE_MS
            if step == "scan":
                raise TimeoutError("PRIVATE-PATH")
            raise OSError("PRIVATE-PATH")

    result = io.evaluate(ST, Driver(ST, normal()), retry=True)
    assert not result["passed"] and result["metrics"]["retries"] == 7
    assert "PRIVATE-PATH" not in json.dumps(result)
    assert len(result["metrics"]["attempts"]) == 14


def test_R02_strict_probe_and_file_limits(tmp_path):
    data = normal()
    for scan in (
        [[True, "ff"]],
        [[2, "ff"], [1, "ff"]],
        [[5001, "ff"]],
        [[0, "00" * 193]],
        [[0, "00" * 192]] * 22,
        [[0, "00"]] * 129,
        [[0, "ff "]],
    ):
        corrupted = deepcopy(data)
        corrupted["probes"]["scan"] = [scan]
        with pytest.raises(ValueError):
            io.replay(ST, corrupted)
    for bad in (dict(data, station="RC-02"), dict(data, production_open=True), dict(data, format="other")):
        with pytest.raises(ValueError):
            io.replay(ST, bad)
    path = tmp_path / "large.json"
    path.write_bytes(b" " * (io.MAX_FILE + 1))
    with pytest.raises(ValueError):
        io.read_file(path)
    path.write_bytes(b'{"format":1,"format":2}')
    with pytest.raises(Problem):
        io.read_file(path)
    with pytest.raises(ValueError):
        io.local_path(Path("sample.exe"))


def test_R02_live_chunk_count_limit():
    class Infinite(io.Replay):
        def read(self, device, step, timeout_ms):
            if step == "scan":
                for i in range(io.MAX_CHUNKS + 1):
                    yield Chunk(i, b"A")
                raise AssertionError("Unbounded consumer")
            else:
                yield from super().read(device, step, timeout_ms)

    data = io.evaluate(ST, Infinite(ST, normal()))
    assert not data["passed"] and data["metrics"]["attempts"][0]["bytes_received"] == io.MAX_CHUNKS


def test_R02_cli_synthetic_capture_replay_and_no_overwrite(monkeypatch, tmp_path, capsys):
    path = tmp_path / "bench.json"
    args = ["rig_io", "--station", ST]
    monkeypatch.setattr(sys, "argv", [*args, "--scenario", "RETRY", "--write-sample", str(path)])
    io.main()
    data = json.loads(capsys.readouterr().out)
    first = path.read_bytes()
    with pytest.raises(SystemExit):
        io.main()
    assert path.read_bytes() == first
    monkeypatch.setattr(sys, "argv", [*args, "--replay", str(path)])
    io.main()
    got = json.loads(capsys.readouterr().out)
    assert got["passed"] and got["scenario"] == "REPLAY" and got["metrics"] == data["metrics"]

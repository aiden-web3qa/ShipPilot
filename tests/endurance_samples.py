"""H03 aggregate evidence and source limits of the two-phase reader."""

import csv
import io
import json
import os
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import pytest

from core.common import utc
from edge.db import connect, migrate
from ops.watch import STATION_FIELDS, observe
from pilot import endurance_samples as samples
from pilot.backlog import DAY, WATCH, analyze_sample


@pytest.mark.parametrize("station", samples.SIZES)
@pytest.mark.parametrize("scenario", samples.SCENARIOS)
def test_ES01_synthetic_evidence(station, scenario):
    report = samples.run(station, scenario)
    dest = Path(os.environ.get("ENDURANCE_REPORT", "artifacts/endurance")) / "samples" / station / scenario
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", "utf8")
    m = report["metrics"]
    assert report["simulated"] and m["source"] == "SIMULATED"
    assert not report["field_signed"] and not report["production_open"] and not m["network_verified"]
    assert report["passed"] == (scenario == "NORMAL") == (not report["issues"])
    if scenario == "NORMAL":
        for name, raw in samples._example(station, scenario).items():
            (dest / f"{name}.csv").write_bytes(raw)
            assert sha256(raw).hexdigest() == m["sha256"][name]
        assert m["station_matched"]
        assert tuple(rows((dest / "offline.csv").read_bytes())[0]) == STATION_FIELDS
        assert (
            samples.check(station, dest / "offline.csv", dest / "recovery.csv", dest / "link.csv")[
                "metrics"
            ]
            == m
        )
        size = samples.SIZES[station]
        assert m["continuous_24h"] and m["link_covered"] and m["conserved"]
        assert m["offline_s"] == DAY and m["samples"] == 1802 and m["link_samples"] == 1801
        assert m["max_gap_ms"] == m["link_gap_ms"] == 60_000 and m["shift_additions"] == [480] * 3
        assert m["min_free_bytes"] == 160_000_000_000 - 1800 * size and m["peak_backlog"] == 1440
        assert m["offline_pending_bytes"] == m["net_drain_bytes"] == 1440 * size
        assert m["recovery_verified_bytes"] == 1800 * size and m["recovery_added_bytes"] == 360 * size
        assert m["first_empty_s"] == m["recovery_s"] == 21600 and not m["final_pending_bytes"]
        assert m["positive_windows"] == len(m["windows"]) == 12
        assert sum(w["net_bytes"] for w in m["windows"]) == m["net_drain_bytes"]
        assert m["windows"][-1]["pending_bytes"] == m["final_backlog"] == 0
    elif scenario == "MISSING_LINK":
        assert not m["link_covered"] and not m["link_samples"] and "link" not in m["sha256"]
    elif scenario == "SAMPLE_GAP":
        assert m["max_gap_ms"] == 120_000 and not m["continuous_24h"]
    elif scenario == "COUNTER_RESET":
        assert m["counters_reset"] and not m["conserved"]
    elif scenario == "NO_DRAIN":
        assert m["net_drain_bytes"] == m["positive_windows"] == 0
        assert m["first_empty_s"] is None and m["final_backlog"] == 1440
    elif scenario == "LINK_FLAP":
        assert not m["link_covered"] and m["continuous_24h"]
    elif scenario == "CLOCK_JUMP":
        assert m["clock_jumps"] >= 1 and not m["continuous_24h"]
    elif scenario == "BYTE_MISMATCH":
        assert not m["conserved"] and m["final_pending_bytes"] == 1 and not m["final_backlog"]


@pytest.fixture(scope="module")
def example():
    return samples._example("ST-03", "NORMAL")


def rows(raw):
    return list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))


def audit(files, kind, stream):
    return samples._analyze("ST-03", "IMPORT", files | {kind: samples._csv(stream)})


def test_ES02_actual_sampler_is_compatible_but_one_sample_is_not_evidence(tmp_path):
    db = tmp_path / "local.sqlite"
    migrate(db)
    log = tmp_path / "offline.csv"
    observe(db, log, single=True)
    result = samples.check("ST-03", log, log)
    m = result["metrics"]
    assert not result["passed"] and result["simulated"] is None
    assert not m["continuous_24h"] and not m["network_verified"] and m["source"] == "UNVERIFIED_IMPORT"
    assert m["samples"] == 2 and not m["link_samples"]
    assert not m["station_matched"] and analyze_sample(log)["samples"] == 1


@pytest.mark.parametrize(
    "case",
    [
        "gap",
        "missing_head",
        "missing_tail",
        "wrong_station",
        "mixed_source",
        "assert_real",
        "early_up",
        "late_up",
        "clock_shift",
        "out_of_order",
        "repeat",
    ],
)
def test_ES03_link_must_match_on_both_sides(example, case):
    data = rows(example["link"])
    if case == "gap":
        del data[9]
    elif case == "missing_head":
        del data[1]
    elif case == "missing_tail":
        data.pop()
    elif case == "wrong_station":
        data[10][2] = "RC-02"
    elif case == "mixed_source":
        data[17][4] = "EXTERNAL_UNVERIFIED"
    elif case == "assert_real":
        for row in data[1:]:
            row[4] = "FIELD_SIGNED"
    elif case == "early_up":
        data[1440][3] = "UP"
    elif case == "late_up":
        data[1441][3] = "DOWN"
    elif case == "clock_shift":
        for i, row in enumerate(data[1:]):
            row[0] = utc(samples.BASE + timedelta(minutes=i, seconds=i / 10))
    elif case == "out_of_order":
        data[3], data[4] = data[4], data[3]
    elif case == "repeat":
        data.insert(41, data[41])
    report = audit(example, "link", data)
    assert not report["passed"] and not report["metrics"]["link_covered"]
    assert not report["metrics"]["network_verified"] and not report["field_signed"]


def test_ES04_aggregate_match_is_never_an_attestation(example):
    data = rows(example["link"])
    for row in data[1:]:
        row[4] = "EXTERNAL_UNVERIFIED"
    report = audit(example, "link", data)
    assert report["passed"] and report["simulated"] is None
    assert report["metrics"]["source"] == "UNVERIFIED_IMPORT"
    assert not report["metrics"]["network_verified"] and not report["production_open"]
    assert not report["field_signed"] and "不能证明" in report["summary"]


@pytest.mark.parametrize(
    ("case", "msg"),
    [
        ("missing_start", "断网段未覆盖"),
        ("missing_end", "断网段未覆盖"),
        ("shift", "三班"),
        ("gap", "超过 90 秒"),
        ("bad_boundary", "首份"),
        ("clock", "时钟"),
        ("disk", "磁盘"),
        ("future", "最老"),
        ("verified_back", "回退"),
        ("bytes_no_delta", "单量"),
        ("signature", "新增验签"),
        ("bad_count", "单量"),
        ("missing_oldest", "最老"),
        ("stalled_window", "持续减少"),
        ("no_new", "新增封存"),
        ("new_after_empty", "新增封存"),
    ],
)
def test_ES05_consistency_and_recovery_progress(example, case, msg):
    kind = (
        "offline"
        if case in ("missing_start", "missing_end", "shift", "disk", "future", "signature")
        else "recovery"
    )
    data = rows(example[kind])
    if case == "missing_start":
        del data[1]
    elif case == "missing_end":
        data.pop()
    elif case == "shift":
        for i in range(482, 962):
            data[i][3:] = data[481][3:]
    elif case == "gap":
        del data[37]
    elif case == "bad_boundary":
        data[1][6] = str(int(data[1][6]) + 1)
    elif case == "clock":
        data[2][1] = "0"
    elif case == "disk":
        data[400][2] = "0"
    elif case == "future":
        data[70][5] = data[90][0]
    elif case == "verified_back":
        data[50][7] = "0"
    elif case == "bytes_no_delta":
        data[50][7] = data[49][7]
    elif case == "signature":
        data[-1][4] = "1439"
        data[-1][6] = str(1439 * samples.SIZES["ST-03"])
        data[-1][7] = str(samples.SIZES["ST-03"])
    elif case == "bad_count":
        data[4][4] = str(int(data[4][3]) + 1)
    elif case == "missing_oldest":
        data[60][5] = ""
    elif case in ("stalled_window", "no_new", "new_after_empty"):
        for i, row in enumerate(data[1:]):
            done = min(i, 30) + max(i - 30, 0) * 5 + min(max(i - 30, 0), 30) * 4
            if case == "no_new":
                done = 4 * i
                row[3] = "1440"
            if case == "new_after_empty":
                # First clear all 1440 outstanding orders. Then accept new work.
                done = 5 * i
                row[3] = str(max(1440, done))
            waiting = int(row[3]) - done
            row[4] = str(waiting)
            row[5] = utc(samples.BASE + timedelta(minutes=done + 1)) if waiting else ""
            row[6] = str(waiting * samples.SIZES["ST-03"])
            row[7] = str(done * samples.SIZES["ST-03"])
    report = audit(example, kind, data)
    assert not report["passed"] and any(msg in issue for issue in report["issues"])
    if case == "stalled_window":
        m = report["metrics"]
        assert m["conserved"] and m["positive_windows"] == 11 and m["final_backlog"] == 0
    if case == "new_after_empty":
        m = report["metrics"]
        assert m["conserved"] and m["first_empty_s"] == 288 * 60 and m["recovery_added_bytes"] > 0


def test_ES09_equivalent_utc_boundary_is_not_a_queue_change(example):
    data = rows(example["recovery"])
    data[1][5] = data[1][5].replace("Z", "+00:00")
    data[1][2] = str(int(data[1][2]) - 100)
    assert audit(example, "recovery", data)["passed"]


@pytest.mark.parametrize(
    ("column", "bad"),
    [
        (0, "2026-01-01T00:00:00"),
        (0, "2026-13-99T00:00:00Z"),
        (1, "NaN"),
        (1, "1.0001"),
        (1, "-1"),
        (1, "9999999"),
        (1, "1e6"),
        (2, "1" * 20),
        (3, "-1"),
        (4, "１２"),
        (5, "not a date"),
        (7, "=1+2"),
    ],
)
def test_ES06_format_is_bounded_and_utc_only(example, column, bad):
    data = rows(example["offline"])[:2]
    data[1][column] = bad
    with pytest.raises(ValueError):
        audit(example, "offline", data)


def test_ES07_malformed_or_oversize_inputs_rejected(tmp_path, example):
    raw = example["offline"]
    header, line = raw.splitlines(keepends=True)[:2]
    for value in (
        b"\xff",
        b"wrong",
        header,
        header + b"\n",
        header + b"a" * 1025,
        header + b'"bad\r\n',
        header + line * 50_001,
    ):
        with pytest.raises(ValueError):
            samples._parse(value, WATCH)
    path = tmp_path / "huge.csv"
    with path.open("wb") as f:
        f.truncate(samples.MAX_SIZE + 1)
    with pytest.raises(ValueError, match="SAMPLE_SIZE"):
        samples.check("ST-03", path, path)
    with pytest.raises(ValueError, match="LOCAL_PATH_REQUIRED"):
        samples._local(Path(r"\\example.invalid\share\watch.csv"))
    for station, scenario in (("UNKNOWN", "NORMAL"), ("ST-03", "WRONG")):
        with pytest.raises(ValueError):
            samples.run(station, scenario)


def test_ES08_cli_is_offline_and_never_replaces_an_existing_report(tmp_path, capsys):
    target = tmp_path / "example"
    args = ["--station", "ST-03"]
    generate = [*args, "--scenario", "NORMAL", "--output", str(target)]
    assert samples.main(generate) == 0
    original = (target / "report.json").read_bytes()
    assert json.loads(capsys.readouterr().out) == json.loads(original)
    inputs = [*args, "--offline", str(target / "offline.csv"), "--recovery", str(target / "recovery.csv")]
    assert samples.main(inputs) == 1
    assert not json.loads(capsys.readouterr().out)["metrics"]["link_covered"]
    output = tmp_path / "audit"
    assert samples.main([*inputs, "--link", str(target / "link.csv"), "--output", str(output)]) == 0
    imported = json.loads((output / "report.json").read_bytes())
    assert imported["simulated"] and imported["scenario"] == "IMPORT"
    assert imported["metrics"] == json.loads(original)["metrics"]
    assert [p.name for p in output.iterdir()] == ["report.json"]
    for bad in (
        args,
        generate,
        [*inputs, "--scenario", "NORMAL"],
        [*inputs, "--link", str(output / "report.json")],
    ):
        with pytest.raises(SystemExit) as error:
            samples.main(bad)
        assert error.value.code == 2
    assert (target / "report.json").read_bytes() == original


def test_ES10_shared_database_isolates_station_and_tenant(tmp_path):
    db = tmp_path / "shared.sqlite"
    migrate(db)
    with connect(db) as c:
        for tenant, site, ref, amounts, signed in (
            ("DEMO", "ST-03", "a", (11, 12), False),
            ("DEMO", "ST-03", "b", (27,), True),
            ("DEMO", "RC-02", "c", (50,), False),
            ("OTHER", "ST-03", "a", (100,), True),
        ):
            c.execute(
                """insert into local_session(tenant,session_id,station,evidence_id,ticket,
                      boot_id,controller_epoch,state) values(?,?,?,?,'t','boot',1,'SEALED')""",
                (tenant, ref, site, ref),
            )
            c.execute(
                """insert into sealed_manifest(tenant,evidence_id,sha256,body,binding_json,sealed_utc)
                      values(?,?,?,?,'{}',?)""",
                (tenant, ref, "1" * 64, b"{}", utc(samples.BASE)),
            )
            for seq, amount in enumerate(amounts, 1):
                c.execute(
                    """insert into local_asset(tenant,evidence_id,asset_id,seq,rel_path,
                          file_size,sha256,state) values(?,?,?,?,?,?,?,'HASHED')""",
                    (tenant, ref, str(seq), seq, f"{tenant}-{ref}-{seq}", amount, "1" * 64),
                )
            if signed:
                c.execute(
                    """insert into transfer(tenant,evidence_id,manifest_sha256,state,receipt_ref)
                          values(?,?,?,'VERIFIED','receipt')""",
                    (tenant, ref, "1" * 64),
                )
    for station, expected in (
        ("ST-03", (2, 1, 23, 27)),
        ("RC-02", (1, 1, 50, 0)),
        (None, (4, 2, 73, 127)),
    ):
        target = tmp_path / f"{station}.csv"
        info = observe(db, target, single=True, station=station)
        header, row = rows(target.read_bytes())
        assert tuple(int(row[i]) for i in (3, 4, 6, 7)) == expected
        if station:
            assert tuple(header) == STATION_FIELDS and row[8] == info["station"] == station
            assert (
                info["tenant"] == "DEMO"
                and samples.check(station, target, target)["metrics"]["station_matched"]
            )
        else:
            assert tuple(header) == WATCH and "station" not in info
    with pytest.raises(ValueError, match="STATION"):
        observe(db, tmp_path / "bad.csv", single=True, station="ST-99")


@pytest.mark.parametrize("kind", ["offline", "recovery"])
@pytest.mark.parametrize("identity", ["legacy", "wrong", "mixed", "empty"])
def test_ES11_reject_unscoped_and_foreign_rows(example, kind, identity):
    table = rows(example[kind])
    if identity == "legacy":
        table = [row[:-1] for row in table]
    elif identity == "wrong":
        for row in table[1:]:
            row[-1] = "RC-02"
    else:
        table[40][-1] = "RC-02" if identity == "mixed" else ""
    report = audit(example, kind, table)
    assert not report["passed"] and not report["metrics"]["station_matched"]
    assert len(report["issues"]) == 1 and "工位" in report["issues"][0]
    if identity == "legacy":
        assert "无法核实" in report["issues"][0]


@pytest.mark.parametrize(("age_ms", "expected"), [(0, True), (2000, True), (2001, False), (60000, False)])
def test_ES12_oldest_cannot_predate_preceding_empty_snapshot(example, age_ms, expected):
    table = rows(example["offline"])
    for row in table[2:]:
        row[5] = utc(samples.BASE - timedelta(milliseconds=age_ms))
    rec = rows(example["recovery"])
    rec[1][5] = table[-1][5]
    report = audit(example | {"recovery": samples._csv(rec)}, "offline", table)
    assert report["passed"] == report["metrics"]["conserved"] == expected

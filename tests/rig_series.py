"""Ensure the matrix is complete and prior measurements are retained."""

import json
import os
import shutil
from copy import deepcopy
from pathlib import Path

import pytest

from core.common import digest
from pilot import rig_series


@pytest.fixture(scope="module")
def matrix(tmp_path_factory):
    target = tmp_path_factory.mktemp("rig-collection") / "new"
    result = rig_series.run(target, 1, 2)
    assert len((target / "attempts.jsonl").read_text("utf8").splitlines()) == 6
    assert len((target / "profiles.csv").read_text("utf-8-sig").splitlines()) == 7
    assert rig_series.check(json.loads((target / "series.json").read_bytes()))
    output = Path(os.environ.get("RIG_REPORT", "artifacts/rig")) / "matrix"
    output.mkdir(exist_ok=True, parents=True)
    for name in ("profiles.csv", "series.json"):
        shutil.copy2(target / name, output / name)
    return target, result


def test_RS01_six_runs_and_non_overwrite(matrix):
    path, result = matrix
    assert len(result["rows"]) == 6 and result["passed"]
    with pytest.raises(FileExistsError):
        rig_series.run(path, 1, 2)
    assert json.loads((path / "series.json").read_bytes()) == result


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "repeat",
        "dimensions",
        "rate",
        "forged_total",
        "fault",
        "outside",
        "wrong_station",
        "reference",
        "copy_speed",
    ],
)
def test_RS02_reject_inconsistent_reports(matrix, case):
    _, doc = matrix
    report = deepcopy(doc)
    first = report["attempts"][0]
    if case == "missing":
        report["attempts"].pop()
    elif case == "repeat":
        report["attempts"][1] = first
    elif case == "dimensions":
        first["video"]["metrics"]["width"] = 320
    elif case == "rate":
        first["video"]["metrics"]["streams"][0]["actual_fps_x100"] = 800
    elif case == "forged_total":
        report["rows"][0][9] = 0
    elif case == "fault":
        first["video"]["metrics"]["upload_verified"] = False
    elif case == "reference":
        first["io"]["metrics"]["calibration"][0]["locked_g"] += 100
    elif case == "copy_speed":
        first["video"]["metrics"]["upload_ms"] *= 10
    elif case == "outside":
        first["io"]["production_open"] = True
    else:
        first["video"]["station"] = "RC-02"
    report.pop("sha256")
    report["sha256"] = digest(report)
    with pytest.raises(ValueError):
        rig_series.check(report)


def test_RS03_stop_leaves_partial_journal_without_pass(tmp_path, monkeypatch):
    folder = tmp_path / "partial"
    original = rig_series.rig_video.check

    def interrupt(station, count, *args, **kw):
        if count > 2:
            raise KeyboardInterrupt()
        return original(station, count, *args, **kw)

    monkeypatch.setattr(rig_series.rig_video, "check", interrupt)
    with pytest.raises(KeyboardInterrupt):
        rig_series.run(folder, 1, 2)
    assert len((folder / "attempts.jsonl").read_text("utf8").splitlines()) == 1
    assert not (folder / "series.json").exists()


def test_RS04_failed_attempt_counts_in_aggregate(matrix):
    _, data = matrix
    doc = deepcopy(data)
    doc["attempts"][0]["video"]["passed"] = False
    rows = rig_series.assess(doc)
    assert rows[0][3] == 1 and all(row[3] == 0 for row in rows[1:])
    doc.update(rows=rows, passed=False)
    doc.pop("sha256")
    assert not rig_series.check(dict(doc, sha256=digest(doc)))


def test_RS05_limits_checked_before_output(tmp_path):
    for n, s in ((0, 2), (21, 2), (1, True), (1, 61)):
        with pytest.raises(ValueError):
            rig_series.run(tmp_path / "none", n, s)
    assert not (tmp_path / "none").exists()

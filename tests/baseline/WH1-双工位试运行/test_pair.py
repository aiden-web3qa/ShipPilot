"""Offline acceptance of the supplied rehearsal and read-only equipment checker."""

import json
import runpy
import shutil
from copy import deepcopy
from pathlib import Path

import pytest

BASE = Path(__file__).resolve().parent
pair = runpy.run_path(str(BASE / "pairrun.py"))
lift = runpy.run_path(str(BASE / "equipment.py"))
REPORT = BASE / "records" / "20261228-021129-117cff1c"
PIN = "e9ae7c9aaf9dc79e8ae05930aad2a4180a38dcd5bf0cbdc00a72a91b19503182"


def original():
    return json.loads((REPORT / "report.json").read_bytes())


def test_complete():
    doc = pair["verify"](REPORT, PIN)
    assert doc["jobs"] == original()["jobs"]
    assert len(doc["steps"]) == 12


def test_wrong_digest():
    with pytest.raises(RuntimeError):
        pair["verify"](REPORT, "0" * 64)


@pytest.mark.parametrize(
    "asset",
    [
        "index.html",
        "receipts.csv",
        "report.json",
        "manifest.json",
        "top.mp4",
        "side.mp4",
        "extra",
        "incomplete",
        "exchange",
    ],
)
def test_altered_copy(tmp_path, asset):
    out = tmp_path / "copy"
    shutil.copytree(REPORT, out)
    if asset == "extra":
        (out / "unknown.txt").write_text("untracked")
    elif asset == "incomplete":
        (out / "INCOMPLETE.txt").write_text("failed")
    elif asset == "exchange":
        a, b, *_ = list(out.glob("*/top.mp4"))
        x, y = a.read_bytes(), b.read_bytes()
        a.write_bytes(y)
        b.write_bytes(x)
    else:
        file = next(out.rglob(asset))
        file.write_bytes(file.read_bytes() + b" ")
    with pytest.raises((RuntimeError, ValueError)):
        pair["verify"](out, PIN)


@pytest.mark.parametrize(
    "field",
    [
        "field_signed",
        "production_open",
        "simulated",
        "version",
        "batch",
        "physical_devices",
        "timeline",
        "pending",
        "dropped",
        "reused",
        "crossed",
        "scope",
        "wrongweight",
        "merged",
        "negative",
        "order",
    ],
)
def test_semantic_check(field):
    doc = original()
    first, second = doc["jobs"][:2]
    if field in ("field_signed", "production_open", "simulated"):
        doc[field] = not doc[field]
    elif field == "version":
        doc["version"] = "1.1.0"
    elif field == "batch":
        doc["batch"] = "../a"
    elif field == "physical_devices":
        doc[field] = 1
    elif field == "timeline":
        doc["steps"].pop()
    elif field == "pending":
        doc["pending_after_restart"]["RC-02"] = 0
    elif field == "dropped":
        doc["jobs"].pop()
    elif field == "reused":
        first["receipt"] = second["receipt"]
    elif field == "crossed":
        first["parcel"], second["parcel"] = second["parcel"], first["parcel"]
    elif field == "scope":
        first["station"] = "RC-02"
    elif field == "wrongweight":
        first["weight_g"] = 1
    elif field == "merged":
        first["media"]["top"] = deepcopy(first["media"]["side"])
    elif field == "negative":
        first["upload_ms"] = -1
    elif field == "order":
        doc["steps"].reverse()
    with pytest.raises(RuntimeError):
        pair["verify_document"](doc)


def test_existing_output(tmp_path):
    marker = tmp_path / "keep"
    marker.write_text("unchanged")
    with pytest.raises(FileExistsError):
        pair["run"](tmp_path)
    assert marker.read_text() == "unchanged"


@pytest.mark.parametrize("site", ["ST-03", "RC-02"])
@pytest.mark.parametrize(
    "mode",
    [
        "zero",
        "unknown",
        "drivers",
        "match",
        "different",
        "duplicate",
        "port",
        "missing",
        "camera",
        "replaced",
        "invalid",
        "partial",
    ],
)
def test_hardware_inventory(tmp_path, site, mode):
    def example(name):
        return json.loads((BASE / "示例配置" / (name + ".json")).read_bytes())

    serial = example("serial")
    serial["scanner"]["serial"] = "DEMO-11"
    serial["scale"]["serial"] = "DEMO-22"
    cameras = example("cameras")
    for k in ["top", "side"]:
        cameras[k] = cameras[k].replace("vid_0000", "vid_0002")
    ports = [dict(serial[k], port="COM" + str(i)) for i, k in enumerate(("scanner", "scale"), 1)]
    views = [cameras[k] for k in ("top", "side")]
    cfg = tmp_path
    if mode == "zero":
        ports = []
        views = []
        cfg = None
    if mode == "unknown":
        cfg = None
    if mode == "different":
        ports[0]["vid"] += 1
    if mode == "duplicate":
        ports.append(ports[1])
    if mode == "port":
        ports[1]["port"] = ports[0]["port"]
    if mode == "missing":
        ports.pop()
    if mode == "camera":
        views.pop()
    if mode == "replaced":
        views[0] = views[0].replace("vid_0002", "vid_0003")
    if mode == "invalid":
        serial = example("serial")
        cameras = example("cameras")
    (tmp_path / "serial.json").write_text(json.dumps(serial))
    if mode != "partial":
        (tmp_path / "cameras.json").write_text(json.dumps(cameras))

    def read(data):
        if mode == "drivers":
            raise OSError("simulated")
        return data

    report = lift["scan"](site, cfg, lambda: read(ports), lambda: read(views))
    text = json.dumps(report)
    assert "DEMO-" not in text and "vid_0002" not in text and "COM1" not in text
    assert report["matched"] == (mode == "match")
    assert report["original_service_supported"] == (site == "ST-03")
    assert all(
        report[k] is False for k in ("serial_opened", "video_captured", "production_open", "field_signed")
    )


def test_duplicate_keys():
    with pytest.raises(ValueError):
        lift["unique"]([("scale", "a"), ("scale", "b")])


def test_wrong_site():
    with pytest.raises(ValueError):
        lift["scan"]("WH1", None, lambda: [], lambda: [])


@pytest.mark.parametrize("site", ["ST-03", "RC-02"])
def test_one_candidate(site):
    doc = lift["scan"](site, None, lambda: [{}], lambda: ["one"])
    assert not doc["matched"] and set(doc["roles"].values()) == {"TOO_FEW"}


@pytest.mark.parametrize("raw", [' \ufeff"含空格 路径" ', "含空格 路径", '"含空格 路径"'])
def test_powershell_input(raw):
    assert pair["entry"](raw) == "含空格 路径"


@pytest.mark.parametrize(
    "issue", ["missing", "empty", "closed", "duplicate", "wrong", "active", "claimed", "ok"]
)
def test_alert_evidence(issue):
    alerts = [
        dict(station=s, code=f, closed=False, claimed="", cleared=True)
        for s, f in [("ST-03", "CAMERA"), ("RC-02", "SCALE")]
    ]
    if issue == "ok":
        pair["check_recovery"](alerts)
        return
    if issue == "empty":
        alerts.clear()
    if issue == "missing":
        alerts.pop()
    if issue == "duplicate":
        alerts.append(alerts[0])
    if issue == "wrong":
        alerts[1]["station"] = "ST-03"
    if issue == "active":
        alerts[1]["cleared"] = False
    if issue == "closed":
        alerts[0]["closed"] = True
    if issue == "claimed":
        alerts[0]["claimed"] = "other"
    with pytest.raises(RuntimeError, match="ALERT_MISSING"):
        pair["check_recovery"](alerts)


@pytest.mark.parametrize(
    "idx,value",
    [
        (0, "REAL"),
        (1, "RC-02"),
        (2, "extra"),
        (3, "x"),
        (4, "0"),
        (4, "1.1"),
        (4, "+1"),
        (4, "０１２３"),
        (5, "not-top"),
        (6, "extra"),
    ],
)
def test_video_metadata(idx, value):
    row = original()["jobs"][0]
    fields = ["SIM", "ST-03", row["parcel"], "a" * 32, "123", "top"]
    assert pair["check_title"](" ".join(fields), row, "top") == ("a" * 32, 123)
    if idx == 6:
        fields.append(value)
    elif idx == 2:
        fields[idx] += value
    else:
        fields[idx] = value
    with pytest.raises(RuntimeError, match="VIDEO_REFERENCE"):
        pair["check_title"](" ".join(fields), row, "top")


def test_second_drill():
    second = pair["verify"](
        BASE / "records" / "复测批次", "47530f94b264cf7d73d0e8dcbb6c778d643c20fcd63ccb7989f2a601f4ad5fa7"
    )
    assert second["batch"] == "54D85048"
    assert {x["receipt"] for x in second["jobs"]}.isdisjoint(x["receipt"] for x in original()["jobs"])


def test_local_relative_directory(tmp_path):
    target = tmp_path / "子目录" / ".." / "新批次"
    assert pair["report_directory"](target) == tmp_path / "新批次"


def test_invalid_directory(tmp_path):
    with pytest.raises(pair["Problem"]) as error:
        pair["report_directory"](tmp_path / "不规范.")
    assert error.value.code == "NET_DIRECTORY"


@pytest.mark.parametrize(
    "mode",
    [
        "ok",
        "first_failure",
        "weight",
        "missing",
        "order",
        "same_receipt",
        "hold",
        "wrong_block",
        "real_input",
        "signed",
    ],
)
def test_station_trial(mode):
    task = runpy.run_path(str(BASE / "station.py"))
    sample = "A.json" if mode == "first_failure" else "F.json"
    doc = json.loads((BASE / "验收证据" / "试录" / sample).read_bytes())["report"]
    if mode == "weight":
        doc["rows"][0]["net_g"] += 1
    if mode == "missing":
        doc["rows"].pop()
    if mode == "order":
        doc["rows"].reverse()
    if mode == "same_receipt":
        doc["rows"][0]["receipt"] = doc["rows"][2]["receipt"]
    if mode == "hold":
        doc["hold"] = "pending"
    if mode == "wrong_block":
        doc["rows"][1]["reason"] = "BIND_FAILED"
    if mode == "real_input":
        doc["camera_simulated"] = False
    if mode == "signed":
        doc["field_signed"] = True
    assert task["expected_trial"](doc) == (mode == "ok")

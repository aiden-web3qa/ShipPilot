"""Delivery ledger acceptance with disposable employee aliases and test evidence."""

import csv
import json
import zipfile
from pathlib import Path

import pytest

from pilot import delivery_ops as ops
from pilot import delivery_ops_field as field
from pilot import persist_archive as ar
from pilot.persist_service import locked


def sample(tmp_path):
    proof = tmp_path / "原始证据-请勿共享.log"
    proof.write_text("private-sample-release", encoding="utf8")
    return dict(
        operator="Operator 1",
        evidence=proof,
        observation="样本完整",
        passed=True,
        shift="白班",
        device="WH1 联调机",
        target="核对采样",
    )


@pytest.fixture
def batch(tmp_path):
    home = tmp_path / "独立演练目录"
    ops.field_init(home)
    return home, sample(tmp_path)


def inspect(home, case="DP01"):
    return next(r for r in ops.field_status(home)["cases"] if r["id"] == case)


def approve(home, case="DP01", **kw):
    return ops.review(
        home, case, **dict({"reviewer": "Reviewer 2", "approved": True, "note": "核对证据完成"}, **kw)
    )


def test_field_matches_dr_criteria(batch):
    home, _ = batch
    view = ops.field_status(home)
    assert not view["ready"] and view["simulated"] and view["revision"] == 0
    assert [row["id"] for row in view["cases"][:6]] == [f"DP{i:02d}" for i in range(1, 7)]
    with Path("docs/中央服务现场复验表.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = [r[:3] for r in list(csv.reader(stream))[1:]]
    assert rows == [[r["id"], r["title"], r["criterion"]] for r in view["cases"][6:]]
    assert len(rows) == 15


@pytest.mark.parametrize("simulated", [True, False])
def test_field_complete_replay_and_reopen(tmp_path, simulated):
    home = tmp_path / "handover"
    view = ops.field_init(home, simulated=simulated, site="测试状态机")
    options = sample(tmp_path)
    for row in view["cases"]:
        key = row["id"]
        current = ops.record(home, key, expected=row, **options)
        pending = next(r for r in current["cases"] if r["id"] == key)
        assert pending["status"] == "REVIEW" and pending["intact"]
        assert not current["ready"]
        current = approve(home, key, expected=pending)
    assert current["complete"] and current["revision"] == 42
    assert current["ready"] is not simulated
    assert current == ops.field_status(home)
    out = tmp_path / "submit.zip"
    check = ops.export(home, out)
    result = ops.verify(out, check["package_sha256"])
    assert result["complete"] and result["simulated"] is simulated
    assert result["ready"] is not simulated
    assert result["production_open"] is result["field_signed"] is False
    # A change to any earlier result invalidates both readiness and the final decision.
    amended = ops.record(home, "DP05", **options)
    assert not amended["complete"] and not amended["ready"]
    assert amended["cases"][-1]["status"] == "PENDING"
    assert amended["revision"] == 43


@pytest.mark.parametrize("bad", ["operator", "shift", "device", "target", "observation"])
def test_field_no_empty_fields(batch, bad):
    home, opt = batch
    opt[bad] = "  "
    with pytest.raises(ValueError):
        ops.record(home, "DP01", **opt)
    assert inspect(home)["status"] == "PENDING"


@pytest.mark.parametrize(
    "update",
    [
        {"passed": "True"},
        {"passed": 1},
        {"passed": False},
        {"target": "xx\nzzz"},
        {"observation": "a" * 501},
        {"shift": None},
        {"operator": "r" * 61},
        {"device": "bad\tname"},
        {"evidence": "relative.txt"},
    ],
)
def test_field_reject_invalid_input(batch, update):
    home, opt = batch
    with pytest.raises(ValueError):
        ops.record(home, "DP01", **(opt | update))
    assert ops.field_status(home)["revision"] == 0


@pytest.mark.parametrize("case", ["DR15", "AC01", "", None])
def test_field_reject_unknown_or_premature(batch, case):
    home, opt = batch
    with pytest.raises(ValueError):
        ops.record(home, case, **opt)


def test_field_new_directories_only(batch):
    home, _ = batch
    with pytest.raises(ValueError):
        ops.field_init(home, simulated=False)
    assert ops.field_status(home)["simulated"]


@pytest.mark.parametrize("actor", ["OPERATOR 1", " Operator1 ", "ｏperator  １", "  "])
def test_field_independent_review(batch, actor):
    home, opt = batch
    ops.record(home, "DP01", **opt)
    with pytest.raises(ValueError):
        approve(home, reviewer=actor)
    assert inspect(home)["status"] == "REVIEW"


def test_field_comments_and_explicit_decision(batch):
    home, opt = batch
    ops.record(home, "DP01", **opt)
    for kw in ({"approved": "False"}, {"note": " "}, {"approved": None}):
        with pytest.raises(ValueError):
            approve(home, **kw)
    assert approve(home, approved=False)["cases"][0]["status"] == "REJECT"
    with pytest.raises(ValueError):
        approve(home)


def test_field_review_failure_and_retest(batch):
    home, opt = batch
    ops.record(home, "DP01", **(opt | dict(passed=False, remedy="核查现场线路")))
    assert approve(home)["cases"][0]["status"] == "FAIL"
    view = ops.record(home, "DP01", **opt)["cases"][0]
    assert view["status"] == "REVIEW" and not view["reviewer"] and not view["note"]
    result = approve(home)
    assert result["cases"][0]["status"] == "PASS" and result["revision"] == 4


def test_field_stale_window_and_cross_batch(batch, tmp_path):
    home, opt = batch
    second = tmp_path / "other"
    before = inspect(home)
    ops.field_init(second)
    with pytest.raises(ValueError):
        ops.record(second, "DP01", expected=before, **opt)
    prior = ops.record(home, "DP01", expected=before, **opt)["cases"][0]
    with pytest.raises(ValueError):
        ops.record(home, "DP01", expected=before, **opt)
    ops.record(home, "DP01", **opt)
    with pytest.raises(ValueError):
        approve(home, expected=prior)
    assert inspect(home)["status"] == "REVIEW"


@pytest.mark.parametrize("action", ["missing", "changed"])
def test_field_revalidate_evidence(batch, tmp_path, action):
    home, opt = batch
    ops.record(home, "DP01", **opt)
    if action == "missing":
        opt["evidence"].unlink()
    else:
        opt["evidence"].write_bytes(b"changed")
    assert inspect(home)["intact"] is False
    with pytest.raises(ValueError):
        approve(home)
    target = tmp_path / "missing.zip"
    with pytest.raises(ValueError):
        ops.export(home, target)
    assert not target.exists()
    assert approve(home, approved=False)["cases"][0]["status"] == "REJECT"


def test_field_no_internal_evidence(batch):
    home, opt = batch
    with pytest.raises(ValueError):
        ops.record(home, "DP01", **(opt | {"evidence": home / "review.key"}))


def test_field_oversize_limit(batch, monkeypatch):
    home, opt = batch
    monkeypatch.setattr(field, "LIMIT", 12)
    with pytest.raises(ValueError):
        ops.record(home, "DP01", **opt)
    opt["evidence"].write_bytes(b"")
    with pytest.raises(ValueError):
        ops.record(home, "DP01", **opt)


@pytest.mark.parametrize("name", ["review.seal", "review.key", "identity.lock"])
def test_field_refuse_torn_records(batch, name):
    home, _ = batch
    if name == "identity.lock":
        (home / name).unlink()
    else:
        file = home / name
        raw = file.read_bytes()
        file.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    with pytest.raises(ValueError):
        ops.field_status(home)


def test_field_exclusive_updates(batch):
    home, opt = batch
    with locked(home), pytest.raises(ValueError):
        ops.record(home, "DP01", **opt)
    assert not ops.field_status(home)["revision"]


def test_field_storage_failure_preserves_history(batch, monkeypatch):
    home, opt = batch
    ops.record(home, "DP01", **opt)
    before = ops.field_status(home)

    def fail(*a):
        raise OSError("secret file name")

    monkeypatch.setattr(ar, "store", fail)
    with pytest.raises(ValueError) as err:
        approve(home)
    assert "secret" not in str(err.value)
    assert ops.field_status(home) == before


def test_field_history_no_paths_and_spreadsheet_safety(batch, tmp_path):
    home, opt = batch
    opt.update(observation="=1+1", shift="＠A", target="-A", device="+test")
    ops.record(home, "DP01", **opt)
    approve(home)
    out = tmp_path / "proof.zip"
    view = ops.export(home, out)
    assert view["package_sha256"] == ar.hashfile(out)
    with zipfile.ZipFile(out) as z:
        assert set(z.namelist()) == {"review.csv", "history.json", "checksums.json", "result.json"}
        for name in z.namelist():
            assert opt["evidence"].name.encode("utf8") not in z.read(name)
            assert opt["evidence"].read_bytes() not in z.read(name)
        rows = list(csv.reader(z.read("review.csv").decode("utf-8-sig").splitlines()))
        assert len(rows) == 22 and len({len(r) for r in rows}) == 1
        assert {"'=1+1", "'＠A", "'-A", "'+test", "未签认"} <= set(rows[1])
        history = json.loads(z.read("history.json"))["history"]
        assert len(history) == 2 and history[0]["observation"] == "=1+1"
        assert history[0]["sha256"] == ar.hashfile(opt["evidence"])


@pytest.mark.parametrize("kind", ["subdir", "existing", "extension"])
def test_field_no_unsafe_export(batch, tmp_path, kind):
    home, _ = batch
    out = {
        "subdir": home / "out.zip",
        "existing": tmp_path / "occupied.zip",
        "extension": tmp_path / "wrong.txt",
    }[kind]
    if kind == "existing":
        out.write_bytes(b"old")
    with pytest.raises(ValueError):
        ops.export(home, out)
    if kind == "existing":
        assert out.read_bytes() == b"old"
    else:
        assert not out.exists()


@pytest.mark.parametrize("change", ["hash", "extra", "case", "check", "history"])
def test_field_verify_detects_changes(batch, tmp_path, change):
    home, opt = batch
    ops.record(home, "DP01", **opt)
    out = tmp_path / "review.zip"
    digest = ops.export(home, out)["package_sha256"]
    content = field.read_zip(out, digest)
    altered = tmp_path / "altered.zip"
    if change == "hash":
        altered = out
        digest = "0" * 64
    elif change == "check":
        with zipfile.ZipFile(altered, "w") as z:
            for k, v in content.items():
                z.writestr(k, v)
            z.writestr("checksums.json", b"{}")
        digest = ar.hashfile(altered)
    else:
        if change == "extra":
            content["../unexpected.txt"] = b"invalid"
        elif change == "case":
            content["review.csv"] += b"extra"
        else:
            content["history.json"] = b"{}"
        digest = field.write_zip(altered, content)
    with pytest.raises(ValueError):
        ops.verify(altered, digest)


def test_field_cli_ledger_roundtrip(tmp_path, capsys):
    evidence = tmp_path / "e.txt"
    evidence.write_bytes(b"proof")
    home = ["--home", str(tmp_path / "record")]
    assert ops.main(["init", *home]) == 0
    assert (
        ops.main(
            [
                "record",
                *home,
                "--case",
                "DP01",
                "--operator",
                "A",
                "--evidence",
                str(evidence),
                "--observation",
                "ok",
                "--shift",
                "morning",
                "--device",
                "build1",
                "--target",
                "ok",
                "--pass",
            ]
        )
        == 0
    )
    args = [
        "review",
        *home,
        "--case",
        "DP01",
        "--reviewer",
        "B",
        "--note",
        "observed",
        "--approve",
        "--revision",
    ]
    assert ops.main([*args, "0"]) == 2
    assert ops.main([*args, "1"]) == 0
    assert ops.main(["status", *home]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["cases"][0]["status"] == "PASS"
    out = tmp_path / "export.zip"
    assert ops.main(["export", *home, "--out", str(out)]) == 0
    assert ops.main(["verify", "--file", str(out), "--expect", ar.hashfile(out)]) == 0
    assert not json.loads(capsys.readouterr().out.splitlines()[-1])["ready"]

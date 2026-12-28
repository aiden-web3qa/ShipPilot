import json
import os
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from phase3 import quality as q
from phase3.quality_eval import benchmark, train


def test_T15_03_candidate_from_pixels():
    for i in range(1, 7):
        raw = q.demo_photo(i)
        with Image.open(BytesIO(raw)) as im:
            assert im.size == (1000, 800)
            im.load()
        pred = q.predict(raw)
        if i == 6:
            assert not pred
        else:
            assert pred and pred[0]["class_id"] == i - 1
            assert q.iou(pred[0]["bbox"], q.sample(i)[1]["bbox"]) > 0.65
    with pytest.raises(ValueError):
        q.predict(b"bad")


def test_T15_03_untrusted_model_and_rollback():
    approved = q.load_model("tuned")
    ref = q.load_model("baseline")
    assert approved["weights_hash"] != ref["weights_hash"]
    for field in ("weights_hash", "classes", "preprocess", "transform"):
        wrong = dict(approved)
        wrong[field] = "other"
        assert not q.compatible(wrong)
        assert q.infer(q.demo_photo(1), wrong) == []
    forged = deepcopy(approved)
    forged["weights"][0][0] += 1
    forged["weights_hash"] = q.weight_hash(forged["weights"])
    assert not q.compatible(forged)
    assert q.compatible(ref)
    assert sha256(q.model_path("tuned", "onnx").read_bytes()).hexdigest() == approved["onnx_hash"]


def test_T15_04_independent_onnx_parity():
    out = Path(os.environ.get("P3_REPORT", "artifacts/p3")) / "quality"
    report = benchmark(out)
    assert report["simulated"] and report["parity"]["cpu"]["mismatch"] == 0
    assert report["parity"]["cpu"]["max_error"] < 1e-4
    manual = report["variants"]["simulated_review"]
    assert (
        sum(b["reviewed"] for b in manual["batch"].values())
        == manual["reviewed"]
        == sum(i % 5 in (1, 3) for i in range(301, 337))
    )
    assert report["test_cases"] >= 24 and not report["released"]
    assert report["variants"]["tuned"]["recall"] > 0.35
    assert json.loads((out / "metrics.json").read_text("utf8"))["split_sha"] == report["split_sha"]


def test_T15_03_rebuild_without_touching_live_files(tmp_path):
    train(tmp_path)
    for n in ("baseline", "tuned"):
        assert q.load_model(n, tmp_path)["weights_hash"] == q.load_model(n)["weights_hash"]
    (tmp_path / "split.json").write_text("{}", "utf8")
    with pytest.raises(ValueError, match="split mismatch"):
        benchmark(tmp_path, tmp_path)

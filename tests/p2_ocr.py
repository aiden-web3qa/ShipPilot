import base64
import json
import os
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from phase2 import ocr


def test_T12_01_pixel_barcode_preserves_leading_zero():
    photo = ocr.label_photo("000086", "F-008")
    # Deliberately remove metadata and re-encode the image.
    with Image.open(BytesIO(photo)) as image:
        buf = BytesIO()
        image.convert("RGB").save(buf, format="JPEG", quality=84)
    result = ocr.recognize(buf.getvalue(), ["OUT-0081", "000086"], "F-008")
    row = result["tracking"]
    assert row["value"] == row["barcode"] == row["raw"] == "000086"
    assert row["matched"] is True and result["seal"]["matched"] is True
    assert ocr.recognize(photo, ["86"], None)["tracking"]["matched"] is False
    assert ocr.recognize(photo, ["OUT-0081"], None)["seal"]["matched"] is None
    assert ocr.recognize(photo, [], None)["tracking"]["matched"] is None
    with Image.open(BytesIO(base64.b64decode(row["crop"].split(",")[1]))) as crop:
        assert crop.width < 640 and crop.height < 480 and not crop.getexif()
    assert all(0 <= p <= 1 for p in row["box"])


def test_T12_01_unknown_cases():
    with pytest.raises(ValueError):
        ocr.recognize(b"broken", [], None)
    buf = BytesIO()
    Image.new("RGB", (640, 480), "white").save(buf, format="JPEG")
    for raw in [buf.getvalue(), ocr.demo_photo("blur"), ocr.demo_photo("glare")]:
        result = ocr.recognize(raw, ["IN-9016"], "F-28")
        assert result["tracking"]["matched"] is None
        assert result["quality"] != "清晰"
    mismatch = ocr.recognize(ocr.demo_photo("mismatch"), ["IN-9016"], "F-28")
    assert mismatch["seal"]["matched"] is False
    unknown = ocr.recognize(ocr.demo_photo("uncertain"), ["IN-9016"], "F-28")
    assert unknown["tracking"]["matched"] is None
    assert len(unknown["tracking"]["candidates"]) == 2
    bad = ocr.label_photo("O016", "F-28")
    assert ocr.recognize(bad, ["0016"], "F-28")["tracking"]["matched"] is None


def test_T12_01_carrier_rules():
    assert ocr.recognize(ocr.demo_photo(), ["IN9016"], "F28")["tracking"]["matched"] is True
    assert (
        ocr.recognize(ocr.demo_photo(), ["IN9016"], "F28", carrier="FIXED")["tracking"]["matched"] is False
    )
    assert (
        ocr.recognize(ocr.demo_photo(), ["IN9016"], "F28", carrier="UNKNOWN")["tracking"]["matched"] is None
    )
    assert ocr.recognize(ocr.demo_photo(), ["IN9016"], "F28")["seal"]["matched"] is False


def test_T12_01_optical_adapter(monkeypatch):
    def fake(image):
        return "IN-9016", 0.63

    row = ocr.recognize(ocr.demo_photo(), ["IN-9016"], "F-28", reader=fake, model_version="FAKE-1")[
        "tracking"
    ]
    assert row["matched"] is None and row["confidence"] <= 0.63

    class Fake:
        def predict(self, input):
            assert input.shape[2] == 3
            yield {"res": {"rec_text": "IN-9016", "rec_score": 0.94}}

    class FakeArray:
        def __getitem__(self, index):
            return self

        def copy(self):
            return self

        shape = (10, 10, 3)

    import sys
    from types import SimpleNamespace

    monkeypatch.setitem(sys.modules, "numpy", SimpleNamespace(asarray=lambda image: FakeArray()))
    adapter = ocr.PaddleLineReader(Fake())
    row = ocr.recognize(ocr.demo_photo(), ["IN-9016"], "F-28", reader=adapter, model_version="FAKE-2")[
        "tracking"
    ]
    assert row["raw"] == "IN-9016" and row["matched"] is True


def test_T12_01_eval_by_carrier():
    report = ocr.sample_report()
    assert len(report["carriers"]) == 2
    for group in report["carriers"]:
        assert group["total"] == sum(
            group[k] for k in ("correct_match", "false_match", "correct_reject", "false_reject", "unknown")
        )
        assert 0 < group["unknown"] < group["total"]
        assert group["false_match"] == 0 and group["false_reject"] == 0
        assert group["human_correction_rate"] is None
    if dest := os.getenv("P2_REPORT"):
        folder = Path(dest)
        folder.mkdir(exist_ok=True, parents=True)
        (folder / "ocr-images").mkdir(exist_ok=True)
        for example in report["examples"]:
            target = folder / example["image"]
            target.write_bytes(ocr.demo_photo(example["scenario"]))
            result = ocr.recognize(
                target.read_bytes(), [example["reference"]], "F-28", carrier=example["carrier"]
            )
            assert result["tracking"]["matched"] is example["observed"]
        (folder / "ocr-samples.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf8")


def test_T12_01_uncertain_must_abstain():
    # A weak line cannot be rounded up onto the decision threshold.
    def nearly(image):
        return "IN-9016", 0.8499999

    result = ocr.recognize(
        ocr.demo_photo(), ["IN-9016"], "F-28", reader=nearly, model_version="edge-confidence"
    )
    assert result["tracking"]["matched"] is None
    # Allowed separators apply when comparing a resolved candidate with the
    # expected format, not to silently merge two different optical readings.
    photo = ocr.label_photo("IN-9016", "F-28", text="IN9016")
    row = ocr.recognize(photo, ["IN9016"], "F-28")["tracking"]
    assert row["matched"] is None and row["value"] is None and len(row["candidates"]) == 2
    ambiguous = ocr.recognize(ocr.label_photo("O016", "F-28"), ["0016"], "F-28")["tracking"]
    assert ambiguous["value"] is None and ambiguous["candidates"] == ["O016", "0016"]
    wrong_shape = BytesIO()
    Image.new("RGB", (640, 420)).save(wrong_shape, format="PNG")
    result = ocr.recognize(wrong_shape.getvalue(), ["0016"], "F-28")
    assert result["tracking"]["matched"] is None and result["seal"]["matched"] is None
    assert not result["tracking"]["crop"]
    with pytest.raises(ValueError):
        ocr.recognize(ocr.demo_photo(), [], None, reader=nearly)


def test_T12_01_human_review_denominators():
    baseline: list[dict[str, bool | None]] = [
        dict(observed=None, ground_truth=True),
        dict(observed=False, ground_truth=False),
        dict(observed=True, ground_truth=False),
        dict(observed=False, ground_truth=True),
    ]
    rows = [dict(v) for v in baseline]
    rows[0]["correction"] = True
    rows[1]["correction"] = False
    summary = ocr.rates(rows)
    assert summary["human_reviewed"] == 2
    assert summary["human_corrections"] == 1
    assert summary["human_correction_rate"] == 0.5
    assert summary["total"] == 4 and summary["unknown"] == 1
    assert summary["false_match"] == 1 and summary["false_reject"] == 1
    assert summary["rates_of_all"]["unknown"] == 0.25
    assert ocr.rates([])["human_correction_rate"] is None
    assert ocr.rates([])["rates_of_all"]["unknown"] is None

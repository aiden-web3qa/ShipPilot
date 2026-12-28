"""Reproduce the sealed synthetic experiment. No customer images are read."""

import json
from hashlib import sha256
from pathlib import Path
from statistics import median
from time import perf_counter

import numpy as np
import onnx
import onnxruntime as ort
from onnx import TensorProto, helper, numpy_helper

from phase3 import quality as q

SPLITS = {
    "train": list(range(101, 149)),
    "validation": list(range(201, 213)),
    "test": list(range(301, 337)),
}
IOU = 0.5


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", "utf8")


def export(model, name, dest):
    weights = np.asarray(model["weights"], dtype=np.float32)
    nodes = [
        helper.make_node("MatMul", ["features", "weights"], ["raw"]),
        helper.make_node("Softmax", ["raw"], ["prob"], axis=1),
    ]
    graph = helper.make_graph(
        nodes,
        "simulated-patch",
        [helper.make_tensor_value_info("features", TensorProto.FLOAT, [None, 11])],
        [helper.make_tensor_value_info("prob", TensorProto.FLOAT, [None, 5])],
        [numpy_helper.from_array(weights, name="weights")],
    )
    proto = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)], ir_version=9)
    onnx.checker.check_model(proto)
    raw = proto.SerializeToString()
    q.model_path(name, "onnx", dest).write_bytes(raw)
    write(q.model_path(name, "json", dest), dict(model, onnx_hash=sha256(raw).hexdigest()))


def train(dest):
    dest.mkdir(exist_ok=True, parents=True)
    data = []
    for seed in SPLITS["train"]:
        raw, target = q.sample(seed)
        _, a = q.features(raw)
        if a is not None and target is not None:
            data.append((a, target["class_id"]))
    x = np.array([d[0] for d in data], dtype=np.float64)
    labels = np.eye(5)[[d[1] for d in data]]

    # Same rows and preprocessing. The second fit learns class residuals of the first fit.
    def fit(y, penalty):
        return np.linalg.lstsq(
            np.vstack([x, np.sqrt(penalty) * np.eye(11)]), np.vstack([y, np.zeros((11, 5))]), rcond=None
        )[0]

    base = fit(labels, 0.12)
    tuned = base + fit(labels - x @ base, 0.001)
    for name, matrix in [("baseline", base), ("tuned", tuned)]:
        weights = (matrix * 9).astype(np.float32)
        model = dict(
            classes=q.CLASSES,
            preprocess=q.PRE,
            transform=q.TRANSFORM,
            allowed=["SIM-CITRUS", "RC-02"],
            threshold=q.THRESHOLD,
            model_version=q.MODEL_VERSION if name == "tuned" else "sim-citrus-localizer-1.0",
            weights=weights.tolist(),
            weights_hash=q.weight_hash(weights),
            fit_count=len(data),
            penalty=0.12,
            residual_penalty=0.001 if name == "tuned" else None,
        )
        export(model, name, dest)
    write(dest / "split.json", SPLITS)


def ratio(n, d):
    return round(n / d, 6) if d else None


def metrics(rows):
    tp = sum(r["tp"] for r in rows)
    pos = sum(r["positive"] for r in rows)
    prompts = sum(r["prompt"] for r in rows)
    fp_normal = sum(r["prompt"] and not r["positive"] for r in rows)
    return dict(
        n=len(rows),
        positive=pos,
        normal=len(rows) - pos,
        true_positive=tp,
        false_positive=prompts - tp,
        miss=pos - tp,
        precision=ratio(tp, prompts),
        recall=ratio(tp, pos),
        normal_false_positive=ratio(fp_normal, len(rows) - pos),
        reviewed=sum(r["review"] for r in rows),
        reviews_per_100=ratio(sum(r["review"] for r in rows) * 100, len(rows)),
        too_small=len(rows) < 20,
    )


def benchmark(out, source=q.ROOT):
    out.mkdir(exist_ok=True, parents=True)
    if json.loads((source / "split.json").read_text("utf8")) != SPLITS:
        raise ValueError("split mismatch")
    model = q.load_model("tuned", source)
    baseline = q.load_model("baseline", source)
    providers = ort.get_available_providers()
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    opts.inter_op_num_threads = 1
    engines = {
        "cpu": ort.InferenceSession(
            str(q.model_path("tuned", "onnx", source)),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
    }
    if "CUDAExecutionProvider" in providers:
        gpu = ort.InferenceSession(
            str(q.model_path("tuned", "onnx", source)),
            sess_options=opts,
            providers=["CUDAExecutionProvider"],
        )
        if "CUDAExecutionProvider" in gpu.get_providers():
            engines["gpu"] = gpu
    parity: dict[str, dict] = {k: dict(max_error=0.0, mismatch=0, ms=[], inferred=0) for k in engines}
    by_variant: dict[str, list[dict]] = {"baseline": [], "tuned": [], "simulated_review": []}
    cases = []
    errors = []
    margins = []
    valid = []
    for sample_id in SPLITS["validation"] + SPLITS["test"]:
        raw, target = q.sample(sample_id)
        start = perf_counter()
        box, f = q.features(raw)
        compute_ms = round((perf_counter() - start) * 1000, 4)
        proposals = {}
        for name, variant in [("baseline", baseline), ("tuned", model)]:
            z = None if f is None else q.scores(f, variant)
            proposals[name] = [] if z is None else q.output(box, z)
            if name == "tuned" and z is not None:
                margins.append(
                    dict(
                        seed=sample_id,
                        confidence=float(z.max()),
                        distance=abs(float(z.max()) - q.THRESHOLD),
                    )
                )
                for lane, session in engines.items():
                    a = perf_counter()
                    predicted = session.run(["prob"], {"features": f.reshape(1, -1)})[0][0]
                    row = parity[lane]
                    row["ms"].append(round(1000 * (perf_counter() - a), 5))
                    row["inferred"] += 1
                    row["max_error"] = max(row["max_error"], float(abs(predicted - z).max()))
                    alt = q.output(box, predicted)
                    row["mismatch"] += int(
                        [(p["class_id"], p["bbox"]) for p in alt]
                        != [(p["class_id"], p["bbox"]) for p in proposals[name]]
                    )
        if sample_id in SPLITS["validation"]:
            valid.append(dict(seed=sample_id, truth=target, tuned=proposals["tuned"]))
            continue
        # A fixed two-in-five manual sampling policy, with simulated perfect labels only where inspected.
        checked = sample_id % 5 in (1, 3)
        proposals["simulated_review"] = [target] if checked and target else []
        batch = f"holdout-{1 + (sample_id - 301) // 12}"
        for name, pred in proposals.items():
            ok = bool(
                pred
                and target
                and pred[0]["class_id"] == target["class_id"]
                and q.iou(pred[0]["bbox"], target["bbox"]) >= IOU
            )
            actual = target["class_id"] if target else None
            guess = pred[0]["class_id"] if pred else None
            by_variant[name].append(
                dict(
                    positive=target is not None,
                    prompt=bool(pred),
                    tp=ok,
                    actual=actual,
                    guess=guess,
                    batch=batch,
                    checked=checked,
                    review=checked if name == "simulated_review" else bool(pred),
                )
            )
            if name == "tuned" and not ok and (target or pred):
                errors.append(sample_id)
                (out / f"error-{sample_id}.jpg").write_bytes(raw)
        cases.append(
            dict(
                seed=sample_id,
                batch=batch,
                station="NEW",
                reference=target,
                proposals=proposals,
                preprocess_ms=compute_ms,
                image_sha=sha256(raw).hexdigest(),
            )
        )
    variants = {}
    for name, rows in by_variant.items():
        summary = metrics(rows)
        summary["batch"] = {
            k: metrics([r for r in rows if r["batch"] == k]) for k in sorted({r["batch"] for r in rows})
        }
        summary["classes"] = {}
        for i, title in enumerate(q.CLASSES[:5]):
            tp = sum(x["tp"] and x["actual"] == i for x in rows)
            n = sum(x["actual"] == i for x in rows)
            proposed = sum(x["guess"] == i for x in rows)
            summary["classes"][title] = dict(
                positives=n,
                predictions=proposed,
                prompts_per_100=ratio(proposed * 100, len(rows)),
                normal_false_positive=ratio(
                    sum(x["guess"] == i and not x["positive"] for x in rows),
                    sum(not x["positive"] for x in rows),
                ),
                precision=ratio(tp, proposed),
                recall=ratio(tp, n),
                too_small=n < 20,
            )
        variants[name] = summary
    for timing in parity.values():
        timing["median_ms"] = median(timing["ms"])
    split_hash = sha256((source / "split.json").read_bytes()).hexdigest()
    report = dict(
        simulated=True,
        simulated_manual="seed % 5 in (1,3), oracle on sampled subset",
        test_cases=len(cases),
        variants=variants,
        validation_cases=len(valid),
        threshold=q.THRESHOLD,
        iou=IOU,
        split_sha=split_hash,
        weights=model["weights_hash"],
        released=False,
        parity=parity,
        threshold_check=dict(
            within_005=sum(m["distance"] <= 0.05 for m in margins),
            nearest=sorted(margins, key=lambda m: m["distance"])[:3],
        ),
        train=dict(
            images=len(SPLITS["train"]),
            features=model["fit_count"],
            penalty=model["penalty"],
            residual_penalty=model["residual_penalty"],
            baseline=baseline["weights_hash"],
        ),
        errors=errors,
        gpu="checked" if "gpu" in engines else "not tested",
        unknown_class="manual only",
        station="NEW",
        quality="synthetic JPEG",
    )
    write(out / "metrics.json", report)
    write(out / "comparisons.json", dict(test=cases, validation=valid))
    return report


if __name__ == "__main__":
    output = Path("artifacts/p3/retrained")
    train(output)
    benchmark(output, output)

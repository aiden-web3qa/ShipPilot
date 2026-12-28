"""Inspection annotation correctness, sample split, and review races."""

import base64
import json
import os
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile

import httpx
import pytest

from core.common import Problem
from lab.cluster import temporary
from lab.runtime import laboratory
from lab.server import serve
from phase3.labels_data import Transform, checked, from_yolo, partition, to_yolo
from phase3.quality import sample

REF = {"class_id": 0, "bbox": [100, 160, 300, 400]}


def record(name, value):
    if root := os.getenv("P3_REPORT"):
        p = Path(root)
        p.mkdir(parents=True, exist_ok=True)
        (p / ("labels-" + name + ".json")).write_text(
            json.dumps(value, ensure_ascii=False, indent=2), "utf8"
        )


def test_T15_01_rotation_crop_and_yolo():
    conversions = []
    for rotation in (0, 90, 180, 270):
        tr = Transform(
            1000,
            800,
            rotation,
            (10, 20, 790, 780) if rotation in (0, 180) else (10, 20, 790, 980),
            631,
            647,
        )
        box: dict = {"class_id": 0, "bbox": [232, 223, 390, 431]}
        screen = tr.preview(box["bbox"])
        back = tr.original(screen)
        exported = to_yolo(dict(box, bbox=back), 1000, 800)
        result = from_yolo(exported, 1000, 800)
        assert result["class_id"] == box["class_id"]
        err = max(abs(left - right) for left, right in zip(result["bbox"], box["bbox"], strict=True))
        assert err <= 1
        conversions.append(
            dict(rotation=rotation, error_px=err, screen=screen, exported=exported, restored=result)
        )
    assert list(map(float, to_yolo(REF, 1000, 800).split())) == [0, 0.20, 0.35, 0.20, 0.30]
    record("roundtrip", conversions)


def test_T15_04_letterbox_and_invalid():
    tr = Transform(1000, 800)
    assert tr.preview(REF["bbox"]) == pytest.approx([64, 166.4, 192, 320])
    assert tr.original([64, 166.4, 192, 320]) == pytest.approx(REF["bbox"])
    for coords in (
        [0, 1, 0, 2],
        [-1, 2, 3, 4],
        [0, 0, 2, 801],
        [1, 1, float("nan"), 50],
        [False, 3, 70, 40],
    ):
        with pytest.raises(Problem):
            checked(coords, 1000, 800)
    for line in ("1 0.4 0.4 0 0.2", "6 0.4 0.4 0.2 0.2", "0 0 0 0.3 0.5", "0 0.5 0.5 nan inf", ""):
        with pytest.raises(Problem):
            from_yolo(line, 1000, 800)
    with pytest.raises(Problem):
        tr.original([64, 5, 200, 410])
    odd = Transform(1000, 799)
    assert odd.spec["padding"] == [0, 64, 0, 65]
    record("letterbox", dict(box=tr.original([64, 166.4, 192, 320]), odd=odd.spec))


def test_T15_03_transitive_closure_and_holdout():
    def row(n, **kw):
        return (
            dict(
                asset_id=str(n),
                order=str(n),
                physical=str(n),
                video=str(n),
                batch=str(n),
                source_hash=str(n),
                near=str(n),
                station="A",
                day=1,
                authorized=True,
                approved=True,
            )
            | kw
        )

    rows = [
        row(0),
        row(1, order="0"),
        row(2, batch="1"),
        row(3, near="2", day=12),
        row(4, physical="3"),
        row(5, station="NEW"),
        row(6, day=9),
        row(7),
        row(8, authorized=False),
        row(9, approved=False),
        row(10, video="4"),
    ]
    split = partition(rows)
    assert split["test"] == ["3", "5"]
    assert split["valid"] == ["6"] and split["train"] == ["7"]
    assert {k for k, v in split["excluded"].items() if v == "CONFLICT"} == {"0", "1", "2", "4", "10"}
    assert split["excluded"]["8"] == "NO_RIGHT" and split["excluded"]["9"] == "UNCONFIRMED"
    assert split == partition(rows[::-1])
    record("holdout", split)


@pytest.fixture(scope="module")
def line(tmp_path_factory):
    with (
        temporary() as pg,
        laboratory(pg, tmp_path_factory.mktemp("labels"), phase3=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=30) as h,
    ):
        init = call((env, h), "samples", {}, who="lead")
        assert init["count"] == 12
        yield env, h


def call(line, path="", body=None, who="reviewer", expected=200, idem=None):
    env, h = line
    url = "/v3/labels" + ("/" + path if path else "")
    r = (
        h.get(url, headers=env.headers(who))
        if body is None
        else h.post(url, json=body, headers=env.headers(who, idem or str(uuid4())))
    )
    assert r.status_code == expected, (r.status_code, r.text[:224])
    return r.content if r.headers.get("content-type") == "application/zip" else r.json()


def edit(frame, boxes, **kw):
    return (
        {k: frame[k] for k in ("asset_id", "source_version", "source_hash", "transform_id", "revision")}
        | dict(boxes=boxes, whole=True, negative=False, reason="复核完整图像的局部", action="SUBMIT")
        | kw
    )


def test_T15_02_deleted_box_not_negative(line):
    data = call(line, "A01")
    assert data["state"] == "OPEN" and not data["history"]
    assert sha256(base64.b64decode(data["image"].split(",")[1])).hexdigest() == data["source_hash"]
    hints = call(line, "A01/hints", {"revision": 0})
    assert hints["boxes"]
    call(line, "A01/hints", {"revision": 0}, who="inspector", expected=409)
    call(line, "A01/corrections", edit(data, [], whole=False), who="inspector", expected=409)
    call(line, "A01/corrections", edit(data, [REF], hint_id="unrecognized"), expected=409)
    res = call(
        line,
        "A01/corrections",
        edit(data, [], whole=False, elapsed_ms=1450, hint_id=hints["hint_id"], reason="误框，尚未查完边缘"),
    )
    assert res["state"] == "OPEN"
    first = call(line, "A01")
    last = first["history"][-1]
    assert last["reason"] == "误框，尚未查完边缘" and last["proposal"]["boxes"] and not last["negative"]
    call(line, "A01/corrections", edit(first, [], negative=True, whole=False), expected=422)
    pending = call(line, "A01/corrections", edit(first, [], whole=True, negative=True))
    assert pending["state"] == "SECOND"
    blind = call(line, "A01", who="inspector")
    assert not blind["history"] and not blind.get("hints")
    call(line, "A01/hints", {"revision": 2}, who="inspector", expected=409)
    call(line, "A01/corrections", edit(blind, [], negative=True), expected=403)
    decision = call(line, "A01/corrections", edit(blind, [], negative=True), who="inspector")
    assert decision["state"] == "APPROVED"
    stats = call(line, who="lead")["trial"]
    assert stats["exposed"] == stats["corrected"] == 1 and stats["mean_ms"] == 1450
    assert call(line)["trial"] is None
    record("negative", dict(deleted=res, second=pending, approved=decision, trial=stats))
    # Synthetic disagreement exercise intentionally checked an incorrect negative. Reopen before freezing.
    call(
        line,
        "A01/corrections",
        dict(revision=decision["revision"], action="REOPEN", reason="复查被误删的目标"),
        who="lead",
    )


def test_T15_05_two_writers_then_dispute(line):
    first = call(line, "A02")
    path = "A02/corrections"
    stale = edit(first, [REF], source_version=2)
    for change in (
        {"source_version": 2},
        {"source_hash": "other"},
        {"transform_id": "changed"},
        {"asset_id": "A07"},
    ):
        call(line, path, edit(first, [REF], **change), expected=409)
    call(line, path, stale | {"source_version": 1, "revision": False}, expected=422)
    key = str(uuid4())
    b = edit(first, [REF])
    with ThreadPoolExecutor(max_workers=2) as pool:

        def race(who):
            env, h = line
            r = h.post("/v3/labels/" + path, headers=env.headers(who, key), json=b)
            return r.status_code, who

        results = sorted(pool.map(race, ["reviewer", "inspector"]))
    assert [code for code, _ in results] == [200, 409]
    winner, other = results[0][1], results[1][1]
    assert call(line, path, b, who=winner, idem=key)["revision"] == 1
    call(line, path, b | {"reason": "换了请求"}, who=winner, idem=key, expected=409)
    d = call(line, "A02", who=other)
    assert not d["history"] and d["state"] == "SECOND"
    disputed = call(line, path, edit(d, [dict(REF, class_id=1)]), who=other)
    assert disputed["state"] == "DISPUTED"
    view = call(line, "A02", who="lead")
    assert len(view["history"]) == 2
    call(line, path, edit(view, [REF], action="RESOLVE"), expected=403)
    done = call(line, path, edit(view, [sample(2)[1]], action="RESOLVE", reason="对照同批图例"), who="lead")
    assert done["state"] == "APPROVED"
    record("concurrency", dict(responses=results, dispute=disputed, final=done))


def test_T15_03_rights_split_withdraw_and_model_switch(line):
    d = call(line, "A03")
    prior = call(line, "A03/hints", {"revision": 0})
    p = d["policy"]
    body = dict(
        station=d["station"], sku=d["sku"], revision=p["revision"], enabled=False, reason="升级机位暂停建议"
    )
    call(line, "policy", body, expected=403)
    call(line, "policy", body, who="lead")
    now = call(line, "A03")
    assert now["policy"]["enabled"] is False
    rejected = call(
        line, "A03/corrections", edit(d, [sample(3)[1]], hint_id=prior["hint_id"]), expected=409
    )
    assert rejected["code"] == "LAYER_OFF"
    assert call(line, "A03")["revision"] == d["revision"]
    call(line, "A03/hints", {"revision": 0}, expected=409)
    try:
        for aid in ["A01", "A03", "A04", "A06", "A09", "A11"]:
            truth = sample(int(aid[1:]))[1]
            for who in ["reviewer", "inspector"]:
                data = call(line, aid, who=who)
                submitted = edit(data, [truth] if truth else [], negative=truth is None)
                call(line, aid + "/corrections", submitted, who)
        call(line, "A11", who="reviewerB", expected=404)
        call(line, "A03", who="otherTenant", expected=404)
        call(line, "A03", who="receiver", expected=403)
        call(line, "snapshots", {}, expected=403)
        frozen = call(line, "snapshots", {}, who="lead")
        file = "snapshots/" + frozen["dataset_id"] + ".zip"
        call(line, file, expected=403)
        data = call(line, file, who="lead")
        with ZipFile(BytesIO(data)) as z:
            doc = json.loads(z.read("manifest.json"))
            assert doc["split"]["excluded"]["A12"] == "NO_RIGHT"
            assert (
                "A09" in doc["split"]["valid"]
                and doc["training_eligible"]
                and doc["counts"]["negative"] == 1
            )
            assert "A11" in doc["split"]["test"]
            assert "A03" in doc["split"]["train"]
            for row in doc["items"]:
                assert sha256(z.read(row["image"])).hexdigest() == row["source_hash"]
                assert sha256(z.read(row["label"])).hexdigest() == row["label_hash"]
                if row["negative"]:
                    assert not z.read(row["label"])
                else:
                    assert (
                        from_yolo(z.read(row["label"]).decode().splitlines()[0], 1000, 800)
                        == sample(int(row["asset_id"][1:]))[1]
                    )
        record("dataset-before", dict(dataset_id=frozen["dataset_id"], counts=doc["counts"]))
        view = call(line, "A03")
        call(line, "A03/withdraw", dict(revision=view["revision"], reason="模拟撤回图像授权"), who="lead")
        call(line, file, who="lead", expected=409)
        call(line, "A03", expected=403)
        updated = call(line, "snapshots", {}, who="lead")
        assert updated["dataset_id"] != frozen["dataset_id"]
        safe = call(line, "snapshots/" + updated["dataset_id"] + ".zip", who="lead")
        with ZipFile(BytesIO(safe)) as z:
            assert all("A03" not in k for k in z.namelist())
            record("dataset", json.loads(z.read("manifest.json")))
        if root := os.getenv("P3_REPORT"):
            (Path(root) / "labels-demo.zip").write_bytes(safe)
    finally:
        call(line, "policy", dict(body, revision=now["policy"]["revision"], enabled=True), who="lead")


def test_T15_01_invalid_and_uncertain_cannot_train(line):
    d = call(line, "A05")
    for box in [
        {"class_id": True, "bbox": REF["bbox"]},
        {"class_id": 9, "bbox": REF["bbox"]},
        dict(REF, bbox=[1, 1, 1, 3]),
    ]:
        call(line, "A05/corrections", edit(d, [box]), expected=422)
    call(line, "A05/corrections", edit(d, [REF], negative=True), expected=422)
    call(line, "A05/corrections", edit(d, [REF], reason=" "), expected=422)
    for who in ("reviewer", "inspector"):
        d = call(line, "A05", who=who)
        result = call(line, "A05/corrections", edit(d, [dict(REF, class_id=5)]), who)
    assert result["state"] == "HELD"
    call(line, "A12", expected=403)

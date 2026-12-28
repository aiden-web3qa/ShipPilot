"""Generate independent simulated acceptance evidence. No bearer tokens or private signing keys."""

import argparse
import base64
import csv
import json
import shutil
import tempfile
import time
from pathlib import Path

import av
import httpx
from PIL import ImageDraw

from edge.capacity import budget
from edge.media.capture import Clip, image
from edge.media.overlay import Overlay
from edge.media.timeline import Timeline, at, clock
from edge.runtime import transaction
from edge.seal import fingerprint, resolve
from edge.verify import verify
from lab.cluster import temporary
from lab.runtime import laboratory
from lab.server import serve
from tests.test_pipeline import make_session, multipart, seed, submit
from tools.recovery_trial import PHASES, run


def save(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf8")


def check(ok):
    if not ok:
        raise ValueError("acceptance mismatch")


def marker_trial(root):
    # The flash belongs to the original source, status dot to the overlay.
    root.mkdir(exist_ok=True, parents=True)
    rows = []
    for label, weight in [("A", 2280), ("B", 1910)]:
        events = Timeline(label)
        events.add(1000, "DYNAMIC", 105)
        events.add(1245, "LOCK", weight)
        events.add(1560, "LOST")
        for idx, (start, length) in enumerate(((1000, 5), (1540, 5))):
            path = root / f"{label}-{idx}.ts"
            copy = root / f"{label}-{idx}-overlay.ts"
            overlay = Overlay(label, "side")
            c = clock("side", start)
            with Clip(path, "side") as raw, Clip(copy, "side") as marked:
                for n in range(length):
                    ms = at(c, n * 9000)
                    frame = image(label, "side", n)
                    color = "white" if 1245 <= ms < 1560 else "black"
                    ImageDraw.Draw(frame).rectangle((287, 41, 316, 69), fill=color)
                    raw.write(frame)
                    # All events, including future ones, have already reached the overlay.
                    time.sleep(0.025)
                    state = events.value(label, ms)
                    stamped = overlay.render(frame, n, "2026-12-25T12:00:00Z", state)
                    marked.write(stamped)
                    if state[0] == "LOCK" and n == 3:
                        stamped.save(root / (label + ".png"))
            with av.open(str(path)) as src, av.open(str(copy)) as dst:
                for original, rendered in zip(src.decode(video=0), dst.decode(video=0), strict=True):
                    ms = at(c, original.pts)
                    state = events.value(label, ms)
                    white = original.to_image().convert("RGB").crop((300, 55, 301, 56)).tobytes()[0] > 150
                    dot = rendered.to_image().convert("RGB").crop((305, 148, 306, 149)).tobytes()[0] > 150
                    check(white == dot == (state[0] == "LOCK") and original.pts == rendered.pts)
                    rows.append(
                        dict(
                            label=label,
                            segment=idx,
                            pts=original.pts,
                            ms=ms,
                            flash=white,
                            lock_dot=dot,
                            state=state[0],
                            grams=state[1],
                        )
                    )
    with (root / "frames.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    check(len(rows) == 20)
    return dict(
        frames=len(rows),
        delay_injected_ms=25,
        pts_mismatch=0,
        visual_mismatch=0,
        lock_event_ms=1245,
        loss_event_ms=1560,
        max_event_to_visible_ms=max(
            min(r["ms"] for r in rows if r["state"] == s) - t for s, t in [("LOCK", 1245), ("LOST", 1560)]
        ),
        gap_ms=[1500, 1540],
    )


def export_case(env, h, root, eid):
    root.mkdir(exist_ok=True, parents=True)
    result = submit(env, h, eid)
    check(result["integrity"] == "VERIFIED")
    with transaction(env.edge) as c:
        row = c.execute(
            "select * from sealed_manifest join trusted_receipt using(tenant,evidence_id)", ()
        ).fetchall()
        row = next(r for r in row if r["evidence_id"] == eid)
        files = c.execute("select * from local_asset where evidence_id=? order by seq", (eid,)).fetchall()
        info = c.execute(
            "select data from session_meta join local_session using(tenant,session_id) where evidence_id=?",
            (eid,),
        ).fetchone()
    manifest = json.loads(row["body"])
    (root / "manifest.json").write_bytes(row["body"])
    (root / "manifest.sha256").write_text(row["sha256"] + "  manifest.json\n", encoding="ascii")
    objects = json.loads(row["objects"])
    save(root / "objects.json", objects)
    save(root / "receipt.json", result["receipt"])
    save(root / "status.json", result)
    check(verify(result["receipt"], manifest, "DEMO", objects, env.keys))
    index = []
    frames = 0
    for item, a in zip(files, manifest["assets"], strict=True):
        src = resolve(env.edge.parent, item["rel_path"])
        check(fingerprint(src) == (a["bytes"], a["sha256"]))
        name = (
            f"{a['seq']:02d}-"
            + (a["view"] or "session")
            + "-"
            + a["role"]
            + ("-mark" if a["role"] == "VIDEO" and a["source_asset_id"] else "")
            + src.suffix
        )
        shutil.copyfile(src, root / name)
        if a["role"] == "TRACE":
            data = json.loads(src.read_bytes())
            frames = len(data["frames"])
            for f in data["frames"]:
                source = next(x for x in manifest["assets"] if x["asset_id"] == f["id"])
                check(at(source["clock"], f["pts"]) == f["ms"])
        index.append(dict(file=name, asset_id=a["asset_id"], source=a["source_asset_id"], size=a["bytes"]))
    save(root / "files.json", index)
    return dict(
        id=eid,
        seal_ms=json.loads(info[0])["seal_ms"],
        frames=frames,
        items=len(index),
        binding=result["binding"],
        completeness=result["completeness"],
        missing=result["missing_items"],
        integrity=result["integrity"],
        version=result["version"],
        time_proof=result["time_proof"],
        gaps=manifest["gaps"],
    )


def main(dest):
    dest.mkdir(exist_ok=True, parents=True)
    report = {"timeline": marker_trial(dest / "marker")}
    save(
        dest / "capacity.json",
        [
            budget(10**10, (100 - x) * 10**8, 90_000_000, 67108864, 190000000, 2000000)
            for x in (50, 69, 70, 84, 85, 94, 95, 99)
        ],
    )
    save(dest / "restart.json", [run(phase) for phase in PHASES])
    with (
        tempfile.TemporaryDirectory() as tmp,
        temporary() as pg,
        laboratory(pg, Path(tmp)) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=40) as h,
    ):
        seed(env, h)
        save(
            dest / "public-keys.json",
            {n: base64.b64encode(k.public_bytes_raw()).decode() for n, k in env.keys.items()},
        )
        report["outbound"] = export_case(env, h, dest / "outbound", make_session(env, h))
        report["return"] = export_case(env, h, dest / "return", make_session(env, h, "RC-02", True, "B-02"))
        save(dest / "resume.json", multipart(env, h))
        save(dest / "readback.json", env.worker.report)
    save(dest / "summary.json", report)
    print("PASS delivery", report, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dest", type=Path, default=Path("artifacts/delivery"))
    main(parser.parse_args().dest)

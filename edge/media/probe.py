import json
import os
import shutil
import subprocess
from pathlib import Path

import av


def ffprobe(path):
    local = Path(__file__).resolve().parents[2] / "node_modules/@ffprobe-installer/win32-x64/ffprobe.exe"
    probe = os.environ.get("P1_FFPROBE") or (str(local) if local.is_file() else shutil.which("ffprobe"))
    if not probe:
        raise RuntimeError("P1_FFPROBE required")
    out = subprocess.run(
        [
            probe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,codec_name,r_frame_rate,pix_fmt:frame=pts_time,key_frame,pict_type",
            "-of",
            "json",
            str(path),
        ],
        check=True,
        timeout=20,
        capture_output=True,
    )
    return json.loads(out.stdout)


def inspect_clip(path, label):
    first = None
    last = None
    n = 0
    with av.open(str(path), "r", format="mpegts") as container:
        container.streams.video[0].cctx.thread_count = 1
        for f in container.decode(video=0):
            if n == 0:
                if not f.key_frame:
                    raise ValueError("not independent")
                first = f.pts
            if f.pts is None or last is not None and f.pts <= last:
                raise ValueError("bad PTS")
            last = f.pts
            red, _, blue = f.to_image().crop((12, 12, 13, 13)).convert("RGB").tobytes()
            if abs(red - blue) < 70 or label != ("A" if red > blue else "B"):
                raise ValueError("foreign frame")
            n += 1
    if not n:
        raise ValueError("missing recording")
    return dict(
        file=path.name,
        frames=n,
        label=label,
        keyframe=True,
        first_pts=first,
        last_pts=last,
        size_bytes=path.stat().st_size,
    )


def keyframe_trial(folder):
    from edge.media.capture import Clip

    path = folder / "gop2.ts"
    with Clip(path, "top", 20) as movie:
        for i in range(42):
            movie.append("A" if i < 20 else "B")
    raw = ffprobe(path)["frames"]
    keys = [round(float(f["pts_time"]) * 1000) for f in raw if f["key_frame"]]
    pts = [k - keys[0] for k in keys]

    def delay(start):
        return min(k - start for k in pts if k >= start)

    return dict(
        keyframes=pts,
        before_ms=delay(1990),
        after_ms=delay(2010),
        allow_copy=max(delay(1990), delay(2010)) <= 1000,
    )

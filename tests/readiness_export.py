"""Phase-three download boundaries on live local capture, including a camera outage."""

import httpx
import pytest

from lab.cluster import temporary
from lab.replay import read
from lab.runtime import laboratory
from lab.server import serve
from tests.test_delivery30 import complete, download, export, pull
from tests.test_workflow24 import post
from worker.bundle import sha, verify


@pytest.mark.parametrize("side_interruption", [False, True], ids=["complete", "interrupted"])
def test_readiness_export_distinguishes_live_recording_gap(tmp_path, side_interruption):
    with (
        temporary() as pg,
        laboratory(pg, tmp_path, phase3=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, trust_env=False, timeout=45) as client,
    ):
        line = env, client
        post(line, "orders/events", read("02")["exchanges"][0]["body"], "adapter")
        if side_interruption:
            env.supervisor.reset[("ST-03", "side")] = 160
        _, req, _ = complete(line)
        job = export(line, req)
        with env.app.state.db.transaction("DEMO") as c:
            evidence = c.execute(
                "select manifest,missing_items from evidence where evidence_id=%s",
                (req["evidence_ids"][0],),
            ).fetchone()
        gaps = evidence["manifest"]["gaps"]
        if not side_interruption:
            assert not gaps and not evidence["missing_items"]
            assert job["status"] == "READY" and not job["blocking_reasons"]
            packet = pull(line, download(line, job))
            assert packet.status_code == 200 and sha(packet.content) == job["zip_sha256"]
            assert verify(packet.content, env.exports.key.public_key())["snapshot_id"] == job["snapshot_id"]
            return
        assert any(gap.startswith("side:") and gap.endswith(":RECONNECT") for gap in gaps)
        assert "GAPS" in evidence["missing_items"]
        assert job["status"] == "PREVIEW_ONLY" and "MISSING_MEDIA" in job["blocking_reasons"]
        assert not job["zip_sha256"]
        path = "exports/" + job["export_id"]
        preview = client.get("/v1/" + path + "/preview", headers=env.headers("lead"))
        assert preview.status_code == 200 and preview.content.startswith(b"%PDF")
        denied = post(
            line,
            path + "/grants",
            dict(
                export_version=job["version"], purpose="INTERNAL", recipient_ref="case-team", reason="核对"
            ),
            "lead",
            409,
        )
        assert denied["code"] == "EXPORT_UNAVAILABLE"

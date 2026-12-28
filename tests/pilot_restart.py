"""Restore the original application data into another PG and process one entirely new test order."""

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic, sleep

import httpx
import psycopg
import pytest
import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core import audit
from core.common import Problem, now, utc
from edge.runtime import transaction
from lab.cluster import temporary
from lab.replay import read
from lab.runtime import laboratory
from lab.server import serve
from ops.reconcile import backup, ledger
from phase3 import timeproof
from pilot.restart import OFF, eligibility, isolated_rehearsal, validate_votes
from tests import p3_labels, p3_recovery, p3_timeproof
from tests.test_delivery30 import complete, download, export, pull
from tests.test_pipeline import make_session, submit
from tests.test_service import key, order, push
from tests.test_station import command, packet, send, wait
from tests.test_workflow24 import case, get, post
from worker.anchor import anchor_once
from worker.bundle import sha, verify


def record(name, result):
    if root := os.environ.get("PILOT_REPORT"):
        folder = Path(root) / "restart"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / (name + ".json")).write_text(json.dumps(result, indent=2, ensure_ascii=False), "utf8")


def identities():
    signers = {r: Ed25519PrivateKey.generate() for r in ("warehouse", "audit")}
    return signers, {r: k.public_key() for r, k in signers.items()}


def test_H06_reject_duplicate_approval_and_replay():
    signers, keys = identities()
    challenge = {"revision": 3, "boot": key(), "ledger": "test-snapshot"}
    votes = [(r, s.sign(rfc8785.dumps(challenge))) for r, s in signers.items()]
    validate_votes(challenge, votes, keys)
    for bad in [[], votes[:1], [votes[0], votes[0]]]:
        with pytest.raises(Problem, match="TWO_APPROVALS_REQUIRED"):
            validate_votes(challenge, bad, keys)
    with pytest.raises(Problem, match="DISTINCT_APPROVERS_REQUIRED"):
        validate_votes(challenge, votes, dict(keys, audit=keys["warehouse"]))
    for stale in (
        dict(challenge, revision=4),
        dict(challenge, ledger="another"),
        dict(challenge, boot=key()),
    ):
        with pytest.raises(Problem, match="APPROVAL_MISMATCH"):
            validate_votes(stale, votes, keys)


def test_H06_unresolved_or_unanchored_blocks_open():
    ok = dict(
        isolated=True,
        old_grants_enabled=False,
        differences=[],
        unresolved=[],
        wrong_objects=0,
        blocked_evidence=[],
        unrecoverable_receipts=[],
        head_agrees=True,
        anchored=23,
        receipts=1,
        packages=1,
        checked=7,
        restored_holds=1,
        revocations=1,
    )
    book = dict(signed_receipts=["a"], head=[23, "hash"], holds=["hold"], revoked=["export"])
    eligibility(ok, book)
    for change in (
        dict(anchored=22),
        dict(head_agrees=False),
        dict(old_grants_enabled=True),
        dict(restored_holds=0),
        dict(revocations=0),
        dict(receipts=0),
        dict(packages=0),
        dict(unresolved=["pending"]),
        dict(wrong_objects=2),
        dict(differences=["extra"]),
        dict(unrecoverable_receipts=["one"]),
    ):
        with pytest.raises(Problem):
            eligibility({**ok, **change}, book)


@pytest.fixture(scope="module")
def incident(tmp_path_factory):
    root = tmp_path_factory.mktemp("first_order")
    snap, book = root / "snapshot", root / "controls"
    with (
        temporary() as pg,
        laboratory(pg, root / "before", phase3=True) as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, timeout=35, trust_env=False) as h,
    ):
        line = env, h
        post(line, "orders/events", read("02")["exchanges"][0]["body"], "adapter")
        _, req, _ = complete(line)
        eid = req["evidence_ids"][0]
        job = export(line, req)
        grant = download(line, job)
        old_zip = pull(line, grant)
        assert old_zip.is_success and verify(old_zip.content, env.exports.key.public_key())["files"]
        before = env.headers("lead")
        p3_timeproof.call(line, "submit", eid)
        assert timeproof.run_once(env) and p3_timeproof.call(line, eid=eid)["proof"]["verified"]
        rid = case(line, "restart")[0]["return_id"]
        p3_recovery.setup_assist(line, rid)
        assert p3_labels.call(line, "samples", {}, who="lead")["count"] == 12
        p3_timeproof.call(line, "submit")
        anchor_once(env.dsns["anchor"], "DEMO", env.vault, env.anchor_sign)
        at = backup(env, snap)
        p3_recovery.restrict(line, rid, eid, job)
        assert pull(line, grant).status_code == 404
        anchor_once(env.dsns["anchor"], "DEMO", env.vault, env.anchor_sign)
        ledger(env, book)
        old = dict(
            at=at,
            job=job,
            eid=eid,
            grant=grant,
            token=before,
            snapshot=snap,
            book=book,
            anchor_key=env.anchor_sign,
        )
        # Start at simulated business stop, including the source shutdown and the fresh cluster bootstrap.
        old["outage"] = now()
        old["start"] = monotonic()
    return old


def first_order(line):
    env, h = line
    item = order("-RESTART", tracking="OUT-1099")
    posted = push(h, env, item)
    assert posted.is_success and posted.json()["status"] == "APPLIED", posted.text
    duplicate = push(h, env, item)
    assert duplicate.is_success and duplicate.json()["status"] in ("APPLIED", "DUPLICATE"), duplicate.text
    scan = dict(packet(h, env), scan_value="OUT-1099", local_ticket_id="DRILL-1099")
    result = send(h, env, scan)
    assert result.status_code == 202, result.text
    sid = result.json()["session_id"]
    wait(h, env, sid)
    assert env.upgrade.execute("TRY", 0)["outcome"] == "WAIT_SEAL"
    tare = dict(packaging_g=180, ice_g=300, other_tare_g=0)
    env.supervisor.replay(sid, "standard", measurements=tare)
    command(h, env, sid, "SET_TARE", **tare, tare_record_id=key()).raise_for_status()
    sleep(0.25)
    command(h, env, sid, "SEAL", weight_version=2, seal_ref="RESUME").raise_for_status()
    wait(h, env, sid, "SEALED")
    with transaction(env.edge) as c:
        local = c.execute(
            """select s.evidence_id, t.state, s.sha256 from sealed_manifest s
             join transfer t using(tenant,evidence_id) join local_session l using(tenant,evidence_id) where session_id=?""",
            (sid,),
        ).fetchone()
        assert local["state"] == "HASHED"
        eid = local["evidence_id"]
    failed = env.upgrade.execute("FAIL", 0)
    assert failed["outcome"] == "ROLLED_BACK" and failed["backlog"] == 1
    success = env.upgrade.execute("TRY", 1)
    back = env.upgrade.execute("ROLLBACK", 2)
    assert success["version"] == "1.2" and back["version"] == "1.1"
    assert back["queue_hash"] == success["queue_hash"] == failed["queue_hash"]
    result = submit(env, h, eid)
    with psycopg.connect(env.owner) as c:
        task = c.execute(
            """select state, input_ref->>'shop', last_error from ship_p1.job where tenant_id='DEMO' and kind='VERIFY' and business_key=%s""",
            (eid,),
        ).fetchone()
        assert task and task[0:2] == ("DONE", "SHOP-A"), (task, result["integrity"])
        assert c.execute(
            "select workers_enabled from ship_p1.service_gate where tenant_id='DEMO' and shop_id='SHOP-B'"
        ).fetchone() == (False,)
    assert result["integrity"] == "VERIFIED" and result["receipt"]
    receipt = result["receipt"]["body"]
    assert result["manifest_sha256"] == local["sha256"] == receipt["manifest_sha256"]
    assert result["binding"] == "BOUND" and receipt["key_id"].startswith("resume-")
    assert submit(env, h, eid)["receipt"] == result["receipt"]
    assert env.upgrade.status()["backlog"] == 0
    assert get(line, "evidence/" + eid)["receipt"] == result["receipt"]
    xs = read("02")["exchanges"]
    rid = "R-RESTART"
    body = dict(
        xs[7]["body"],
        external_return_no="EXT-RESTART",
        return_id=rid,
        order_id=item["order_id"],
        kind="REFUND_ONLY",
        expected_tracking=[],
        lines=[dict(package_line_id="L-RESTART", quantity=1)],
        deadline_at=utc(now() + timedelta(days=1)),
        event_id=key(),
    )
    returned = post(line, "returns", body, "adapter", 201)
    assert get(line, "returns/" + rid) == returned and returned["latest_eval"]
    req = dict(xs[19]["body"], return_id=rid, evidence_ids=[eid], case_version=returned["version"])
    job = export(line, req)
    assert job["status"] == "READY", job
    data = pull(line, download(line, job))
    assert data.is_success and sha(data.content) == job["zip_sha256"]
    archive = verify(data.content, env.exports.key.public_key())
    assert archive["files"]
    marker = anchor_once(env.dsns["anchor"], "DEMO", env.vault, env.anchor_sign)
    rows = audit.audit_rows(env.dsns["inspector"], "DEMO")
    check = audit.validate_chain(rows, marker, env.anchor_sign.public_key(), "DEMO")
    assert check["anchored"] == len(rows) and not check["unchecked_tail"]
    assert {rid, eid, job["export_id"]} <= {r["resource_id"] for r in rows}
    approvals = sum(r["action"] == "RESTART_SIGN" for r in rows)
    assert approvals == 2
    assert any(str(r["actor_id"]).startswith("resume-") for r in rows)
    with psycopg.connect(env.owner) as c:
        c.execute("set local search_path=ship_p1,pg_catalog")
        assert c.execute("select count(*) from receipt where evidence_id=%s", (eid,)).fetchone() == (1,)
        assert c.execute(
            "select count(*) from sale_order where order_id=%s", (item["order_id"],)
        ).fetchone() == (1,)
        assert not c.execute(
            "select 1 from service_gate where recycle_enabled or submission_enabled or ((read_enabled or write_enabled or workers_enabled) and (shop_id<>'SHOP-A' or tenant_id<>'DEMO'))"
        ).fetchone()
    return dict(
        first_evidence=eid,
        first_receipt=receipt["receipt_id"],
        verified_files=len(archive["files"]),
        new_objects=len(receipt["objects"]),
        active_shop="SHOP-A",
        peer_shop_workers=False,
        approvals=approvals,
        anchored=len(rows),
        order_replayed=True,
        binding=result["binding"],
        zip_sha256=job["zip_sha256"],
        receipt_key=receipt["key_id"],
        pending_during_switch=failed["backlog"],
        queue_verified=True,
        reader_after=back["version"],
        reader_failure=failed["outcome"],
    )


def test_H06_H07_H09_restore_to_verified_order(incident, tmp_path):
    d = incident
    signers, keys = identities()
    with isolated_rehearsal(d["snapshot"], d["book"], d["anchor_key"], tmp_path / "rebuilt", keys) as env:
        m = env.metrics
        m.update(
            recovery_point=d["at"],
            outage=utc(d["outage"]),
            isolated_ready=utc(now()),
            rpo_seconds=round((d["outage"] - datetime.fromisoformat(d["at"])).total_seconds(), 3),
            isolated_recovery_seconds=round(monotonic() - d["start"], 3),
        )
        votes = [(role, k.sign(env.challenge)) for role, k in signers.items()]
        with pytest.raises(Problem, match="TWO_APPROVALS_REQUIRED"):
            env.begin(votes[:1])
        with psycopg.connect(env.owner) as c:
            c.execute("set local search_path=ship_p1,pg_catalog")
            assert not c.execute("select 1 from service_gate where " + OFF).fetchone()
            old = c.execute(
                "select output_ref,zip_sha256 from export_job where export_id=%s and status='REVOKED'",
                (d["job"]["export_id"],),
            ).fetchone()
            assert old is not None
            raw = (env.exports.root / old[0] / "archive.zip").read_bytes()
            assert sha(raw) == old[1] == d["job"]["zip_sha256"]
            m["prior_files"] = len(verify(raw, env.old_export_key)["files"])
        with serve(env.app) as url, httpx.Client(base_url=url, timeout=30, trust_env=False) as h:
            line = env, h
            assert h.get("/readyz").status_code == 503
            env.begin(votes)
            assert h.get("/readyz").json()["ready"]
            with pytest.raises(Problem, match="ONE_DRILL_ONLY"):
                env.begin(votes)
            path = "/v1/evidence/" + d["eid"]
            oldstatus = h.get(path, headers=d["token"]).status_code
            assert oldstatus == 401
            assert pull(line, d["grant"]).status_code == 404
            held = get(line, "evidence/" + d["eid"])
            assert held["version"] == 3 and held["receipt"]["body"]["evidence_id"] == d["eid"]
            with env.app.state.db.transaction("DEMO") as c:
                assert c.execute(
                    "select 1 from hold where evidence_id=%s and released_at is null", (d["eid"],)
                ).fetchone()
            m.update(old_grant_blocked=True, freeze_preserved=True, old_login_status=oldstatus)
            assert all(
                m["stopped"][k] > 0
                for k in (
                    "manual_tasks",
                    "revoked_graphs",
                    "stopped_projections",
                    "stopped_shadow",
                    "stopped_tsa",
                    "restricted_frames",
                )
            )
            assert h.get("/v3/shadow", headers=env.headers("lead")).status_code == 404
            assert (
                h.get("/v2/returns/Rrestart/assist/graph", headers=env.headers("lead")).status_code == 404
            )
            m.update(first_order(line))
            m.update(verified_at=utc(now()), simulated_rto_seconds=round(monotonic() - d["start"], 3))
            assert m["first_evidence"] != d["eid"]
            assert m["simulated_rto_seconds"] > m["isolated_recovery_seconds"] > 0
    assert m["reclosed"] and m["final_anchored"] > m["anchored"]
    record(
        "first-order",
        dict(
            passed=True,
            simulated=True,
            issues=[],
            metrics=m,
            summary="本机隔离恢复后，双人模拟签认及新单验签通过。原有撤权和保全继续生效，演练入口已关闭。",
            limitation="同一主机两套临时数据库，模拟签认，无人工等待、外部接单和跨域灾备。未验证正式业务恢复目标。",
        ),
    )


def test_H07_fault_closes_trial(incident, tmp_path):
    d = incident
    signers, keys = identities()
    with pytest.raises(RuntimeError, match="SIMULATED_INTERRUPTION"):
        with isolated_rehearsal(
            d["snapshot"], d["book"], d["anchor_key"], tmp_path / "stopped", keys
        ) as env:
            env.begin([(role, k.sign(env.challenge)) for role, k in signers.items()])
            raise RuntimeError("SIMULATED_INTERRUPTION")
    assert env.metrics["reclosed"] and env.metrics["final_anchored"] > env.metrics["prior_anchored"]
    record(
        "aborted",
        dict(
            simulated=True,
            passed=True,
            action="SIMULATED_INTERRUPTION",
            reclosed=True,
            anchored=env.metrics["final_anchored"],
            production_open=False,
        ),
    )


def test_H07_shop_gate_and_old_mapping(tmp_path):
    """An active A may verify an A package, never a stale A lease after an A → B switch."""
    with (
        temporary() as pg,
        laboratory(pg, tmp_path / "scope") as env,
        serve(env.app) as url,
        httpx.Client(base_url=url, timeout=35, trust_env=False) as h,
    ):
        post((env, h), "orders/events", read("02")["exchanges"][0]["body"], "adapter")
        other = order("-SWITCH", shop="SHOP-B", tracking="OUT-9910")
        push(h, env, other, who="adapterB").raise_for_status()
        eid = make_session(env, h)
        unbound = make_session(env, h, "RC-02", unknown=True, label="UNKNOWN")
        for item in (eid, unbound):
            assert submit(env, h, item, job=False)["integrity"] == "VERIFYING"

        def gate(shop, enabled):
            with psycopg.connect(env.owner) as c:
                assert (
                    c.execute(
                        "update ship_p1.service_gate set workers_enabled=%s where tenant_id='DEMO' and shop_id=%s",
                        (enabled, shop),
                    ).rowcount
                    == 1
                )

        q = env.worker.queue
        gate("SHOP-B", False)
        lease = q.claim("VERIFY", "scope", 120)
        assert lease["business_key"] == eid and lease["input_ref"]["shop"] == "SHOP-A"
        assert q.claim("VERIFY", "scope", 120) is None
        gate("SHOP-A", False)
        published = []
        assert not q.finish(lease, lambda c: published.append(True))
        gate("SHOP-A", True)
        assert q.heartbeat(lease, 120)
        # Inject a mapping change between claim and publish directly in this disposable
        # DB. Normal rebind requests are denied while verification is in progress.
        with psycopg.connect(env.owner) as c:
            c.execute("set local search_path=ship_p1,pg_catalog")
            assert (
                c.execute(
                    "update binding set ended_at=clock_timestamp() where evidence_id=%s and ended_at is null",
                    (eid,),
                ).rowcount
                == 1
            )
            assert (
                c.execute(
                    """insert into binding(tenant_id,evidence_id,mapping_version,order_id,package_id,started_at,reason)
                select tenant_id,evidence_id,mapping_version+1,%s,%s,clock_timestamp(),'SIMULATED_REBIND'
                from evidence where evidence_id=%s""",
                    (other["order_id"], other["packages"][0]["package_id"], eid),
                ).rowcount
                == 1
            )
            c.execute(
                "update evidence set mapping_version=mapping_version+1,version=version+1 where evidence_id=%s",
                (eid,),
            )
        assert not q.heartbeat(lease, 120)
        assert not q.finish(lease, lambda c: published.append(True))
        assert not published
        with psycopg.connect(env.owner) as c:
            c.execute(
                "update ship_p1.job set lease_until=clock_timestamp()-interval '1 minute' where job_id=%s",
                (lease["job_id"],),
            )
        assert q.claim("VERIFY", "retry", 120) is None
        gate("SHOP-B", True)
        unscoped = q.claim("VERIFY", "retry", 120)
        assert unscoped["business_key"] == unbound and "shop" not in unscoped["input_ref"]
        assert q.claim("VERIFY", "retry", 120) is None

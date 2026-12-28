"""H06 on a real PostgreSQL copy and sealed simulated camera footage."""

import json
from copy import deepcopy
from uuid import uuid4

import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from psycopg.types.json import Jsonb

from core.common import Problem
from edge.runtime import transaction
from lab.server import serve
from pilot.continuity_replay import capture, replay
from pilot.persist_service import Repository, locked, open_generation
from tests.storage_service import capture as record
from tests.storage_service import order, users


@pytest.fixture(scope="module")
def pair(tmp_path_factory):
    base = tmp_path_factory.mktemp("h6-replay")
    home = base / "home"
    with locked(home):
        repo = Repository(home)
        with repo.live() as live:
            with users(live) as (admin, second, service, sender):
                order(service)
                eid = record(sender, admin)["id"]
            export = str(uuid4())
            expired = str(uuid4())
            with psycopg.connect(live.owner) as c:
                c.execute("set local search_path=ship_p1,pg_catalog")
                for job in [export, expired]:
                    snapshot = uuid4()
                    c.execute(
                        """insert into export_job(tenant_id,export_id,return_id,case_version,version,snapshot_id,snapshot,purpose,status,blocking_reasons)
                             select 'DEMO',%s,return_id,version,1,%s,%s,'INTERNAL','QUEUED','[]' from return_case
                             where tenant_id='DEMO'""",
                        (job, snapshot, Jsonb(dict(snapshot_id=str(snapshot), sources=[dict(eid=eid)]))),
                    )
                c.execute(
                    """insert into delivery values('DEMO',%s,%s,'lab-contact',now(),'{}',false)""",
                    (uuid4(), export),
                )
                c.execute(
                    """insert into export_approval values('DEMO',%s,'SHOP-A','request','contact','staff',now()+interval '1 hour',null)""",
                    (uuid4(),),
                )
                c.execute(
                    """insert into role_scope values('DEMO','not-visible','REVIEWER','WH1','SHOP-A',now()+interval '2 days',null)"""
                )
                c.execute(
                    """insert into role_scope values('DEMO','shorter','REVIEWER','WH1','SHOP-A',now()+interval '2 days',null)"""
                )
                c.execute(
                    """insert into p3_label_frame values('DEMO','SHOP-A','frame',1,%s,'x','1','{}',true,1,'APPROVED')""",
                    ("1" * 64,),
                )
                c.execute(
                    """insert into p2_comparison values('DEMO','SHOP-A','case',%s,1,now(),'batch','model','sha','{}',array['sample'],null)""",
                    (uuid4(),),
                )
            with live.freeze:
                point = repo.backup("manual")
            with psycopg.connect(live.owner) as c:
                c.execute("set local search_path=ship_p1,pg_catalog")
                c.execute(
                    """insert into hold values ('DEMO',%s,%s,'sensitive-note','hidden-staff',now(),now()+interval '1 day',null,null)""",
                    (uuid4(), eid),
                )
                c.execute(
                    "update export_job set status='REVOKED',version=version+1 where export_id=%s", (export,)
                )
                c.execute(
                    "update export_job set expires_at=now()-interval '1 day' where export_id=%s", (expired,)
                )
                c.execute("update delivery set correction_due=true")
                c.execute("update role_scope set revoked_at=now() where actor_id='not-visible'")
                c.execute(
                    "update role_scope set expires_at=now()+interval '1 hour' where actor_id='shorter'"
                )
                c.execute("update station set enabled=false where station_id='ST-03'")
                c.execute("update p3_label_frame set authorized=false where asset_id='frame'")
                c.execute("insert into p2_sample_withdrawal values('DEMO','SHOP-A','batch','sample',now())")
            with live.freeze:
                ledger = capture(live)
            restored = base / "isolated"
            repo.verify(point, restored)
            with open_generation(
                restored, repo.key, repo.data["password"], restore=restored / "postgres"
            ) as trial:
                yield live, trial, ledger, eid


def test_h06_ledger_has_no_role_names_or_hold_plaintext(pair):
    live, trial, ledger, eid = pair
    encoded = json.dumps(ledger)
    assert ledger["tenant"] == "DEMO" and ledger["holds"][0]["evidence_id"] == eid
    assert not any(
        v in encoded
        for v in ("sensitive-note", "hidden-staff", "not-visible", "sender1", "shorter", "lab-contact")
    )
    assert ledger["audit"]["count"] > 0 and len(ledger["audit"]["hashes"]) == ledger["audit"]["count"]
    assert ledger["audit"]["head"] == ledger["audit"]["hashes"][-1]


@pytest.mark.parametrize(
    "name",
    [
        "holds",
        "rights",
        "signature_b64",
        "revocations",
        "disabled",
        "withdrawals",
        "graphs",
        "audit",
        "removed",
        "corrections",
        "source",
        "labels",
        "gates",
        "at",
    ],
)
def test_h06_signed_ledger_rejects_modified_fields(pair, name):
    live, trial, ledger, eid = pair
    altered = deepcopy(ledger)
    altered[name] = "bad"
    with pytest.raises(Problem, match="REPLAY_SIGNATURE"):
        replay(trial, altered)


def test_h06_ledger_rejects_untrusted_signer(pair, monkeypatch):
    live, trial, ledger, eid = pair
    monkeypatch.setattr(trial, "anchor_sign", Ed25519PrivateKey.generate())
    with pytest.raises(Problem, match="REPLAY_SIGNATURE"):
        replay(trial, ledger)


@pytest.mark.parametrize("name", ["tenant", "format"])
def test_h06_wrong_replay_scope(pair, name):
    live, trial, ledger, eid = pair
    with pytest.raises(Problem, match="REPLAY_SCOPE"):
        replay(trial, dict(ledger, **{name: "T2"}))


def test_h06_no_replay_on_live_generation(pair):
    live, trial, ledger, eid = pair
    with pytest.raises(Problem, match="NOT_ISOLATED"):
        replay(live, ledger)
    with pytest.raises(Problem, match="REPLAY_SOURCE"):
        capture(trial)
    with psycopg.connect(live.owner) as c:
        assert c.execute(
            "select read_enabled from ship_p1.service_gate where tenant_id='DEMO' and shop_id='SHOP-A'"
        ).fetchone() == (True,)


def test_h06_no_replay_with_http_pool(pair):
    live, trial, ledger, eid = pair
    with serve(trial.app):
        with pytest.raises(Problem, match="NOT_ISOLATED"):
            replay(trial, ledger)


def test_h06_no_replay_with_another_client(pair):
    live, trial, ledger, eid = pair
    with psycopg.connect(trial.owner), pytest.raises(Problem, match="NOT_ISOLATED"):
        replay(trial, ledger)


def test_h06_no_replay_with_wrong_database(pair, monkeypatch):
    live, trial, ledger, eid = pair
    monkeypatch.setattr(trial, "owner", live.owner)
    with pytest.raises(Problem, match="REPLAY_DATABASE"):
        replay(trial, ledger)


def test_h06_replay_closes_gates_and_restricts_only_target(pair):
    live, trial, ledger, eid = pair
    result = replay(trial, json.loads(json.dumps(ledger)))
    assert result["holds"] == 1 and result["revocations"] == 2 and result["restricted"] >= 4
    assert result["unresolved"] == [] and result["isolated"]
    assert replay(trial, ledger) == result
    with psycopg.connect(trial.owner) as c:
        c.execute("set local search_path=ship_p1,pg_catalog")
        assert (
            c.execute("""select read_enabled,write_enabled,recycle_enabled,submission_enabled,workers_enabled from service_gate
                    where tenant_id='DEMO' and shop_id='SHOP-A'""").fetchone()
            == (False,) * 5
        )
        assert c.execute(
            "select read_enabled from service_gate where tenant_id='T2' and shop_id='SHOP-A'"
        ).fetchone() == (True,)
        assert c.execute(
            "select count(*) from hold where evidence_id=%s and released_at is null", (eid,)
        ).fetchone() == (1,)
        assert c.execute("select status,version from export_job order by status").fetchall() == [
            ("EXPIRED", 2),
            ("REVOKED", 2),
        ]
        assert c.execute("select correction_due from delivery").fetchone() == (True,)
        assert c.execute("select revoked_at is not null from export_approval").fetchone() == (True,)
        assert c.execute("select enabled from station where station_id='ST-03'").fetchone() == (False,)
        assert c.execute(
            "select revoked_at is not null from role_scope where actor_id='not-visible'"
        ).fetchone() == (True,)
        assert c.execute(
            "select expires_at<now()+interval '2 hours' from role_scope where actor_id='shorter'"
        ).fetchone() == (True,)
        assert c.execute(
            "select authorized,state from p3_label_frame where asset_id='frame'"
        ).fetchone() == (False, "WITHDRAWN")
        assert c.execute("select invalidated_at is not null from p2_comparison").fetchone() == (True,)
    with transaction(trial.edge) as db:
        assert db.execute("select frozen from transfer where evidence_id=?", (eid,)).fetchone()[0] == 1
    with transaction(live.edge) as db:
        assert db.execute("select frozen from transfer where evidence_id=?", (eid,)).fetchone()[0] == 0
    with psycopg.connect(live.owner) as c:
        assert c.execute("select revoked_at is null from ship_p1.export_approval").fetchone() == (True,)


def test_h06_recovered_copy_must_not_reappear_after_local_disposal(pair):
    live, trial, ledger, eid = pair
    with transaction(live.edge) as db:
        aid, size = db.execute(
            "select asset_id,file_size from local_asset where evidence_id=? order by seq limit 1", (eid,)
        ).fetchone()
        db.execute("update transfer set bound_version=1 where evidence_id=?", (eid,))
        db.execute(
            """insert into cleanup_intent values('DEMO',?,'test-batch','permit','2020-01-01',1,'FINISHED')""",
            (eid,),
        )
        db.execute(
            """insert into released_copy values('DEMO',?,?,'test-batch',?,'2020-01-01')""", (eid, aid, size)
        )
    try:
        result = replay(trial, capture(live))
        assert result["removed"] == 1
        assert any(i["id"] == aid and i["issue"] == "REMOVED_COPY_PRESENT" for i in result["unresolved"])
    finally:
        with transaction(live.edge) as db:
            db.execute("delete from released_copy where batch='test-batch'")
            db.execute("delete from cleanup_intent where batch='test-batch'")


def test_h06_export_with_replaced_snapshot_is_blocked(pair):
    live, trial, ledger, eid = pair
    ident = ledger["revocations"][0]["id"]
    with psycopg.connect(trial.owner) as c:
        old = c.execute(
            "select snapshot_id from ship_p1.export_job where export_id=%s", (ident,)
        ).fetchone()
        assert old
        c.execute("update ship_p1.export_job set snapshot_id=%s where export_id=%s", (uuid4(), ident))
    try:
        result = replay(trial, ledger)
        assert any(i["id"] == ident and i["issue"] == "CHANGED" for i in result["unresolved"])
    finally:
        with psycopg.connect(trial.owner) as c:
            c.execute("update ship_p1.export_job set snapshot_id=%s where export_id=%s", (old[0], ident))

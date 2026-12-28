"""H06/H07/H09. Single-use continuity rehearsal on a new, disposable local cluster only."""

import secrets
from contextlib import contextmanager
from datetime import timedelta
from uuid import uuid4

import jwt
import psycopg
import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from core import audit
from core.app import Dependencies, Settings, create_app
from core.common import Problem, digest, now, require
from core.db import scope
from core.storage import Store
from core.uow import Context
from edge.devices.control import CONFIG
from edge.pilot import config
from edge.routes import install
from edge.scale.window import CFG
from edge.status import StationState
from edge.supervisor import Supervisor
from lab.cluster import temporary
from lab.runtime import ACTORS, LabAuth, Laboratory
from ops.reconcile import assets, compare, restore, signed
from phase3.upgrade import Update
from worker.anchor import anchor_once
from worker.export import Engine
from worker.verify import Verifier

ROLES = ("warehouse", "audit")
GATE = "tenant_id='DEMO' and shop_id='SHOP-A'"
FRESH = ("adapter", "picker", "reviewer", "lead")
OFF = "write_enabled or workers_enabled or submission_enabled or read_enabled or recycle_enabled"


def eligibility(result, book):
    require(result["isolated"] and not result["old_grants_enabled"], 409, "NOT_ISOLATED")
    require(
        not any(
            result[k]
            for k in (
                "differences",
                "unresolved",
                "wrong_objects",
                "blocked_evidence",
                "unrecoverable_receipts",
            )
        ),
        409,
        "UNRECONCILED",
    )
    require(
        result["head_agrees"] and book["head"] and book["head"][0] == result["anchored"] > 0,
        409,
        "UNANCHORED_TAIL",
    )
    require(
        result["receipts"] == len(book["signed_receipts"]) > 0
        and result["packages"] > 0
        and result["checked"] > 0,
        409,
        "MISSING_BASELINE",
    )
    require(
        len(book["holds"]) == result["restored_holds"] > 0
        and len(book["revoked"]) == result["revocations"] > 0,
        409,
        "MISSING_RESTRICTIONS",
    )


def validate_votes(challenge, votes, keys):
    """Test identities, never production sign-off. Both signatures cover the exact same recovery."""
    require(
        len(votes) == 2 and {r for r, _ in votes} == set(ROLES) and set(keys) == set(ROLES),
        403,
        "TWO_APPROVALS_REQUIRED",
    )
    require(len({pk.public_bytes_raw() for pk in keys.values()}) == 2, 403, "DISTINCT_APPROVERS_REQUIRED")
    for role, vote in votes:
        try:
            keys[role].verify(vote, rfc8785.dumps(challenge))
        except (InvalidSignature, TypeError) as exc:
            raise Problem(403, "APPROVAL_MISMATCH") from exc


def _roles(owner):
    dsns = {}
    with psycopg.connect(owner) as c:
        for role in ("api", "inspector", "anchor", "worker"):
            user = "resume_" + role
            pw = secrets.token_hex(24)
            c.execute(
                sql.SQL("create role {} login password {} in role {}").format(
                    sql.Identifier(user), sql.Literal(pw), sql.Identifier("ship_" + role)
                )
            )
            dsns[role] = make_conninfo(owner, user=user, password=pw)
    return dsns


def _journal(c, actor, action, details):
    audit.append(c, Context("DEMO", actor, str(uuid4())), action, "SHOP-A", details)


class _Sandbox(Laboratory):
    """Re-use the restored objects and DB. No reseed, old issuer or internet-facing endpoints."""

    def __init__(self, owner, root, manifest, book, anchor_key, attestors):
        self.owner = owner
        self.root = root
        self.edge = root / "edge.sqlite3"
        self.vault = root / "anchors"
        self.anchor_sign = anchor_key
        self.boot = str(uuid4())
        self._attestors = attestors
        self._spent = False
        self._names = {u: f"resume-{self.boot[:10]}-{u}" for u in FRESH}
        self._book = book
        conf = config()
        require(conf["environment"] == "simulation" and conf["allow_submission"] is False, 409, "LAB_ONLY")
        self.config_hash = digest({"pilot": conf, "devices": CONFIG, "window": CFG})
        self.dsns = _roles(owner)
        self.ticket_sign = Ed25519PrivateKey.generate()
        self.ticket_key = self.ticket_sign.public_key()
        self.local_sign = Ed25519PrivateKey.generate()
        self.user_sign = Ed25519PrivateKey.generate()
        self.device_sign = Ed25519PrivateKey.generate()
        self.local = StationState(self.edge, self.boot, self.ticket_key, self.config_hash)
        self.settings = Settings("lab", self.dsns["api"], conf["max_offline_seconds"])
        self.storage = Store(root / "objects")
        self.keys = {
            k: Ed25519PublicKey.from_public_bytes(bytes.fromhex(v))
            for k, v in manifest["keys"].items()
            if k != "export"
        }
        self.old_export_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(manifest["keys"]["export"]))
        signer = Ed25519PrivateKey.generate()
        key_id = "resume-" + self.boot[:10]
        require(key_id not in self.keys, 409, "KEY_COLLISION")
        self.keys[key_id] = signer.public_key()
        self.local.receipt_keys = self.keys
        self.worker = Verifier(self.dsns["worker"], "DEMO", self.storage, signer, key_id)
        self.exports = Engine(
            self.dsns["worker"],
            "DEMO",
            self.storage,
            self.keys,
            Ed25519PrivateKey.generate(),
            root / "packages",
        )
        self.deps = Dependencies(
            LabAuth(self.user_sign.public_key(), self.device_sign.public_key()),
            self.ticket_sign,
            {},
            self.local,
            storage=self.storage,
            exports=self.exports,
        )
        self.app = create_app(self.settings, self.deps)
        self.app.state.bucket = self.storage
        self.metrics = {}
        with psycopg.connect(owner, row_factory=dict_row) as c:
            scope(c, "DEMO")
            self._rev = self._controls(c)
        self._challenge = dict(
            mode="LOCAL_SIMULATION_ONLY",
            tenant="DEMO",
            shop="SHOP-A",
            station="ST-03",
            snapshot=digest(manifest),
            ledger=digest(book),
            head=book["head"],
            boot=self.boot,
            revision=self._rev,
        )
        self.supervisor = Supervisor(self.local, self.lookup)
        try:
            install(self.app, self.supervisor, self.verify_local)
            self.upgrade = Update(self)
        except BaseException:
            self.supervisor.close()
            raise

    def headers(self, who, idem=None, device=None, claims=None):
        # Upload retries address the fresh operator saved in the sealed manifest.
        if who == self._names["picker"] and device == "ST-03":
            who = "picker"
        require(who in self._names and not claims, 403, "DEMO_ACTOR_ONLY")
        return super().headers(who, idem, device, {"sub": self._names[who]})

    def local_headers(self, station, paired=False, who=None):
        require(station == "ST-03" and not paired and who is None, 403, "STATION_SCOPE")
        token = jwt.encode(
            dict(
                sub=self._names["picker"],
                station=station,
                boot=self.boot,
                iss="urn:paired-station",
                aud="local",
                paired=False,
                iat=now(),
                exp=now() + timedelta(minutes=10),
            ),
            self.local_sign,
            algorithm="EdDSA",
        )
        return {"X-Contract-Version": "1.1", "Authorization": "Bearer " + token}

    @property
    def challenge(self):
        return rfc8785.dumps(self._challenge)

    def _controls(self, c):
        gate = c.execute("select revision from service_gate where " + GATE + " for update").fetchone()
        require(
            gate and not c.execute("select 1 from service_gate where " + OFF).fetchone(),
            409,
            "NOT_ISOLATED",
        )
        require(
            c.execute(
                """select 1 from station where station_id='ST-03' and tenant_id='DEMO'
            and enabled and config_sha256=%s""",
                (self.config_hash,),
            ).fetchone(),
            409,
            "CONFIG_MISMATCH",
        )
        head = c.execute(
            "select chain_seq,row_hash from chain_head where tenant_id='DEMO' and chain_id='main' for update"
        ).fetchone()
        require([head["chain_seq"], head["row_hash"]] == self._book["head"], 409, "LEDGER_CHANGED")
        for query in (
            "shift_ticket where revoked_at is null",
            "access_grant where revoked_at is null",
            "export_approval where revoked_at is null",
            "read_lease where closed_at is null",
            "release_permit where state in ('ISSUED','CONFIRMED')",
            "p2_delivery",
            "p2_task where status='PENDING'",
            "p3_shadow_gate where mode='SHADOW'",
            "p3_cursor where enabled",
            "p3_projection",
            "p3_label_policy where enabled",
            "p3_timeproof where state='QUEUED' or lease is not null",
            "job where kind<>'ANCHOR' and state in ('WAIT','RUNNING','FAILED')",
        ):
            require(not c.execute("select 1 from " + query).fetchone(), 409, "PENDING_OR_UNSAFE")
        for t, h, e, *_ in self._book["holds"]:
            require(
                c.execute(
                    "select 1 from hold where tenant_id=%s and hold_id=%s and evidence_id=%s and released_at is null",
                    (t, h, e),
                ).fetchone(),
                409,
                "MISSING_HOLD",
            )
        for tenant, job in self._book["revoked"]:
            require(
                c.execute(
                    "select 1 from export_job where tenant_id=%s and export_id=%s and status='REVOKED'",
                    (tenant, job),
                ).fetchone(),
                409,
                "MISSING_REVOCATION",
            )
        return gate["revision"]

    def begin(self, votes):
        require(not self._spent, 409, "ONE_DRILL_ONLY")
        validate_votes(self._challenge, votes, self._attestors)
        require(
            not self.supervisor.problems("ST-03") and not self.supervisor.recovery, 409, "STATION_UNSAFE"
        )
        with psycopg.connect(self.owner) as c:
            c.execute("set local search_path=ship_p1,pg_catalog")
            require(not compare(self.storage.root, assets(c)), 409, "OBJECT_CHANGED")
        with psycopg.connect(self.owner, row_factory=dict_row) as c:
            scope(c, "DEMO")
            require(self._controls(c) == self._rev, 409, "STALE_CLEARANCE")
            for role, sig in votes:
                _journal(
                    c,
                    "sim-" + role,
                    "RESTART_SIGN",
                    dict(
                        challenge=digest(self._challenge),
                        signature=sig.hex(),
                        key=self._attestors[role].public_bytes_raw().hex(),
                    ),
                )
            # Restored identities stay disabled. Only fresh trial identities can use SHOP-A.
            c.execute("update role_scope set revoked_at=clock_timestamp() where revoked_at is null")
            for actor, person in self._names.items():
                c.execute(
                    """insert into role_scope values('DEMO',%s,%s,'WH1','SHOP-A',clock_timestamp()+interval '10 minutes',null)""",
                    (person, ACTORS[actor][1]),
                )
            actor = self._names["adapter"]
            c.execute("insert into source_scope values ('DEMO',%s,'SYNTHETIC','DEMO','SHOP-A')", (actor,))
            c.execute(
                "insert into return_source values('DEMO',%s,'DEMO','SHOP-A','SYNTHETIC',true)", (actor,)
            )
            require(
                c.execute(
                    """update service_gate set read_enabled=true,write_enabled=true,workers_enabled=true,
                submission_enabled=false,recycle_enabled=false,revision=revision+1,reason='LOCAL_FIRST_ORDER' where """
                    + GATE
                    + " and revision=%s",
                    (self._rev,),
                ).rowcount
                == 1,
                409,
                "STALE_CLEARANCE",
            )
            _journal(c, "sim-drill", "RESTART_LOCAL", dict(revision=self._rev + 1, simulation=True))
        self._spent = True

    def close_trial(self):
        with psycopg.connect(self.owner, row_factory=dict_row) as c:
            scope(c, "DEMO")
            c.execute(
                """update service_gate set read_enabled=false,write_enabled=false,workers_enabled=false,
                recycle_enabled=false,submission_enabled=false,revision=revision+1,reason='REHEARSAL_END' where """
                + GATE
            )
            for table in ("role_scope", "shift_ticket", "access_grant"):
                c.execute("update " + table + " set revoked_at=clock_timestamp() where revoked_at is null")
            _journal(c, "sim-drill", "RESTART_CLOSED", dict(simulation=True))
            require(
                not c.execute("select 1 from service_gate where " + OFF).fetchone(), 409, "CLOSE_FAILED"
            )
        self.metrics["reclosed"] = True
        anchor = anchor_once(self.dsns["anchor"], "DEMO", self.vault, self.anchor_sign)
        rows = audit.audit_rows(self.dsns["inspector"], "DEMO")
        chain = audit.validate_chain(rows, anchor, self.anchor_sign.public_key(), "DEMO")
        require(chain["anchored"] == len(rows), 409, "TAIL_AFTER_DRILL")
        self.metrics["final_anchored"] = len(rows)


@contextmanager
def isolated_rehearsal(snapshot, book, anchor_key, root, attestors):
    """No target DSN accepted. The only mutable database is created here and destroyed on exit."""
    pk = anchor_key.public_key()
    journal = signed(book, pk)
    manifest = signed(snapshot, pk)
    with temporary() as owner:
        result = restore(snapshot, book, pk, owner, root)
        eligibility(result, journal)
        env = _Sandbox(owner, root, manifest, journal, anchor_key, dict(attestors))
        try:
            env.metrics.update(
                prior_objects=result["checked"],
                prior_anchored=result["anchored"],
                prior_tables=result["tables"],
                prior_receipts=result["receipts"],
                prior_packages=result["packages"],
                prior_proofs=result["timeproofs"],
                stopped=result["stopped"],
                reclosed=False,
                production_open=False,
                business_rto_seconds=None,
            )
            yield env
        finally:
            try:
                env.supervisor.close()
            finally:
                if env._spent:
                    env.close_trial()

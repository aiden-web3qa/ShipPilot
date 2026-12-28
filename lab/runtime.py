"""Ephemeral lab identity issuer, private loopback PostgreSQL and simulated equipment.
Nothing in core imports lab. An authenticated device assertion replaces physical mTLS only in the lab."""

import secrets
from contextlib import contextmanager
from datetime import timedelta
from typing import Any
from uuid import uuid4

import jwt
import psycopg
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from psycopg import sql
from psycopg.conninfo import make_conninfo

from core.app import Dependencies, Settings, create_app
from core.common import Problem, digest, now
from core.db import fresh_database
from core.identity import Identity
from edge.db import migrate
from edge.pilot import config
from edge.status import StationState

ACTORS = {
    "inspector": ("DEMO", "REVIEWER", ["SHOP-A"]),
    "evaluator": ("DEMO", "EVALUATOR", ["SHOP-A"]),
    "reviewer": ("DEMO", "REVIEWER", ["SHOP-A"]),
    "reviewerB": ("DEMO", "REVIEWER", ["SHOP-B"]),
    "adapter": ("DEMO", "ORDER_SOURCE", ["SHOP-A"]),
    "adapterB": ("DEMO", "ORDER_SOURCE", ["SHOP-B"]),
    "picker": ("DEMO", "PACKER", ["SHOP-A"]),
    "pickerB": ("DEMO", "PACKER", ["SHOP-B"]),
    "appeal": ("DEMO", "APPEAL", ["SHOP-A"]),
    "lead": ("DEMO", "SUPERVISOR", ["SHOP-A"]),
    "both": ("DEMO", "SUPERVISOR", ["SHOP-A", "SHOP-B"]),
    "receiver": ("DEMO", "RECEIVER", ["SHOP-A"]),
    "otherTenant": ("T2", "ORDER_SOURCE", ["SHOP-A"]),
    "otherPicker": ("T2", "PACKER", ["SHOP-A"]),
}


class LabAuth:
    def __init__(self, users, devices):
        self.identity = Identity(users, "urn:lab", "ship")
        self.devices = devices

    def verify(self, request, rid, device_only=False):
        ctx = self.identity.verify(request, rid)
        proof = request.headers.get("x-lab-proof")
        if proof:
            try:
                data = jwt.decode(
                    proof,
                    self.devices,
                    algorithms=["EdDSA"],
                    issuer="urn:station",
                    audience="device",
                    options={"require": ["exp", "iat", "sub", "tenant"]},
                )
                if data["tenant"] != ctx.tenant:
                    raise Problem(403, "TENANT_MISMATCH")
                ctx.cert = data["sub"]
            except jwt.InvalidTokenError as exc:
                raise Problem(403, "INVALID_DEVICE") from exc
        return ctx


class Laboratory:
    freeze: Any
    durable_key: Any

    def __init__(
        self, owner, root, phase2=False, phase3=False, pilot=False, durable_key=None, restored=False
    ):
        self.persistent = durable_key is not None
        self.restored = restored
        self.durable_key = durable_key or (lambda name: Ed25519PrivateKey.generate())
        self.pilot = pilot
        self.second = phase2 or phase3 or pilot
        self.third = phase3 or pilot
        self.owner = owner
        self.root = root
        self.vault = root / "audit-vault"
        self.edge = root / "station.sqlite3"
        self.boot = str(uuid4())
        conf = config()
        from edge.devices.control import CONFIG
        from edge.scale.window import CFG

        self.config_hash = digest({"pilot": conf, "devices": CONFIG, "window": CFG})
        self.ticket_sign = self.durable_key("ticket")
        self.ticket_key = self.ticket_sign.public_key()
        self.anchor_sign = self.durable_key("anchor")
        self.user_sign = Ed25519PrivateKey.generate()
        self.device_sign = Ed25519PrivateKey.generate()
        self.dsns: dict[str, str] = {}
        if self.persistent:
            from pilot.persist_edge import prepare
            from pilot.persist_pg import migrate as migrate_pg

            prepare(self)
            fresh = migrate_pg(owner)
            if fresh != self.durable_key.fresh:
                raise RuntimeError("DATABASE_GENERATION_MISMATCH")
        else:
            fresh_database(owner)
            fresh = True
        migrate(self.edge)
        with psycopg.connect(owner) as c:
            for role in ("api", "inspector", "anchor", "worker"):
                un = "lab_" + role
                pw = secrets.token_hex(24)
                if (
                    self.persistent
                    and c.execute("select 1 from pg_roles where rolname=%s", (un,)).fetchone()
                ):
                    c.execute(
                        sql.SQL("alter role {} login password {}").format(
                            sql.Identifier(un), sql.Literal(pw)
                        )
                    )
                else:
                    c.execute(
                        sql.SQL("create role {} login password {} in role {}").format(
                            sql.Identifier(un), sql.Literal(pw), sql.Identifier("ship_" + role)
                        )
                    )
                self.dsns[role] = make_conninfo(owner, user=un, password=pw)
            if fresh:
                c.execute("set local search_path=ship_p1,pg_catalog")
                from psycopg.types.json import Jsonb

                from lab.replay import read

                rule = read("03")
                c.execute(
                    "insert into policy(tenant_id,policy_id,kind,body,active_from) values('DEMO',%s,'RISK',%s,'2000-01-01')",
                    (rule["name"], Jsonb(rule)),
                )
                for tenant, shop in [("DEMO", "SHOP-A"), ("DEMO", "SHOP-B"), ("T2", "SHOP-A")]:
                    c.execute(
                        "insert into service_gate values(%s,%s,true,true,false,true,true,1,'isolated simulation')",
                        (tenant, shop),
                    )
                for station, profile in conf["stations"].items():
                    c.execute(
                        """insert into station(tenant_id,station_id,warehouse_id,config_sha256,cert_ref,enabled,required_role)
                         values('DEMO',%s,'WH1',%s,%s,true,%s)""",
                        (station, self.config_hash, station, profile["role"]),
                    )
                for user, (tenant, group, shops) in ACTORS.items():
                    if user in ("evaluator", "inspector") and not self.third:
                        continue
                    for shop in shops:
                        c.execute(
                            """insert into role_scope values (%s,%s,%s,'WH1',%s,clock_timestamp()+interval '12 hours',null)""",
                            (tenant, user, group, shop),
                        )
                        if group == "ORDER_SOURCE":
                            c.execute(
                                "insert into return_source values(%s,%s,'DEMO',%s,'SYNTHETIC',true)",
                                (tenant, user, shop),
                            )
                            c.execute(
                                "insert into source_scope values(%s,%s,'SYNTHETIC','DEMO',%s)",
                                (tenant, user, shop),
                            )
        self.local: Any = StationState(self.edge, self.boot, self.ticket_key, self.config_hash)
        self.local.persistent = self.persistent
        self.deps = Dependencies(
            LabAuth(self.user_sign.public_key(), self.device_sign.public_key()),
            self.ticket_sign,
            {},
            self.local,
        )
        self.settings = Settings("lab", self.dsns["api"], conf["max_offline_seconds"])
        from core.storage import Store
        from worker.verify import Verifier

        self.storage = Store(root / "private-bucket")
        self.deps.storage = self.storage
        signing = self.durable_key("receipt")
        self.keys = {"lab-receipt-1": signing.public_key()}
        self.local.receipt_keys = self.keys
        self.worker = Verifier(self.dsns["worker"], "DEMO", self.storage, signing, "lab-receipt-1")
        from worker.export import Engine

        self.exports = Engine(
            self.dsns["worker"],
            "DEMO",
            self.storage,
            self.keys,
            self.durable_key("exports"),
            root / "exports",
        )
        self.deps.exports = self.exports
        self.app = create_app(self.settings, self.deps)
        self.app.state.bucket = self.storage
        from edge.routes import install
        from edge.supervisor import Supervisor

        self.local_sign = Ed25519PrivateKey.generate()
        self.supervisor = Supervisor(self.local, self.lookup)
        install(self.app, self.supervisor, self.verify_local)
        self.session = secrets.token_urlsafe(32)
        from lab.web import attach

        try:
            attach(self)
        except BaseException:
            self.supervisor.close()
            raise

    def lookup(self, row, d):
        from core import orders, uow

        who = d["actor"]
        value = d["scan"]["scan_value"]
        if not value or row["station"] in self.supervisor.offline:
            return dict(candidates=[], truncated=False)
        b = dict(scan_value=value, shop_id=None, carrier=None, purpose=d["scan"]["purpose"])
        return uow.execute(
            self.app.state.db,
            uow.Context("DEMO", who, str(uuid4())),
            "lookupParcel",
            row["session_id"],
            b,
            "lookupParcelResult",
            200,
            orders.lookup_scope,
            orders.lookup,
            orders.repeat_lookup,
        )

    def local_headers(self, station, paired=False, who=None):
        if who is None:
            who = {"ST-03": "picker", "RC-02": "receiver"}[station]
        claims = dict(
            sub=who,
            station=station,
            boot=self.boot,
            iss="urn:paired-station",
            aud="local",
            paired=paired,
            iat=now(),
            exp=now() + timedelta(minutes=10),
        )
        return {
            "X-Contract-Version": "1.1",
            "Authorization": "Bearer " + jwt.encode(claims, self.local_sign, algorithm="EdDSA"),
        }

    def verify_local(self, req):
        try:
            token = req.headers.get("authorization", "")
            if not token.startswith("Bearer "):
                raise Problem(401, "PAIR_REQUIRED")
            claims = jwt.decode(
                token[7:],
                self.local_sign.public_key(),
                algorithms=["EdDSA"],
                issuer="urn:paired-station",
                audience="local",
                options={"require": ["exp", "iat", "sub", "station", "boot", "paired"]},
            )
            if claims["boot"] != self.boot:
                raise Problem(403, "BOOT_CHANGED")
            return claims["sub"], claims["station"], claims["paired"]
        except jwt.InvalidTokenError as e:
            raise Problem(401, "PAIR_REQUIRED") from e

    def shift_body(self, station="ST-03"):
        return {"station_id": station, "boot_id": self.boot, "config_sha256": self.config_hash}

    def headers(self, who, idem=None, device=None, claims=None):
        start = now()
        tenant = "DEMO" if hasattr(self, "accounts") else ACTORS[who][0]
        jwt_body = dict(
            sub=who,
            tenant=tenant,
            iss="urn:lab",
            aud="ship",
            iat=start,
            nbf=start,
            exp=start + timedelta(minutes=15),
        )
        jwt_body.update(claims or {})
        token = jwt.encode(jwt_body, self.user_sign, algorithm="EdDSA")
        result = {"Authorization": "Bearer " + token, "X-Contract-Version": "1.1"}
        if idem:
            result["Idempotency-Key"] = idem
        if device:
            dv = dict(
                sub=device,
                tenant=tenant,
                iss="urn:station",
                aud="device",
                iat=start,
                exp=start + timedelta(minutes=10),
            )
            result["X-Lab-Proof"] = jwt.encode(dv, self.device_sign, algorithm="EdDSA")
        return result


@contextmanager
def laboratory(owner, root, *, phase2=False, phase3=False, pilot=False):
    root.mkdir(exist_ok=True, parents=True)
    kit = Laboratory(owner, root, phase2=phase2, phase3=phase3, pilot=pilot)
    try:
        yield kit
    finally:
        kit.supervisor.close()

"""Append-only time proof association for isolated simulated receipt work."""

import json
import zipfile
from datetime import datetime
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

from fastapi import Request, Response
from psycopg.types.json import Jsonb

from core import audit, uow
from core.common import Problem, digest, now, require, utc
from core.grants import gate
from core.identity import scopes
from phase3.access import scope
from phase3.timeproof_legacy import DEMO_ID, available, old_station, outstanding, rotation_check, source
from phase3.timeproof_tsa import DER, PEM, POLICY, Simulation, TimeProofProvider, query

PATH = "/v3/timeproof"
STAFF = ("SUPERVISOR", "REVIEWER")
LEADS = ("SUPERVISOR",)
LOOKUP = "select * from p3_timeproof where shop_id='SHOP-A' and source_id=%s"


def check_source(proof, view):
    require(
        proof["digest"] == view["manifest_sha256"]
        and proof["policy"] == POLICY
        and str(proof["receipt_id"]) == view["receipt_id"]
        and str(proof["evidence_id"]) == view["evidence_id"]
        and proof["manifest_version"] == view["manifest_version"],
        409,
        "SOURCE_CHANGED",
    )


def validate_stored(env, row, view, wrong=False):
    check_source(row, view)
    require(row["state"] == "VERIFIED_SIMULATION", 409, "NO_PROOF")
    tsa = env.timeproof.tsa
    archived = getattr(env, "persistent", False) and bytes(row["root_der"]) != tsa.root.public_bytes(DER)
    if archived:
        tsa = env.durable_key.retired(row)
    for obj, key in ((tsa.signer, "issuer_der"), (tsa.root, "root_der"), (tsa.crl, "crl_der")):
        require(bytes(row[key]) == obj.public_bytes(DER), 409, "TRUST_ARCHIVE_CHANGED")
    expected = view["manifest_sha256"]
    if wrong:
        expected = ("0" if expected[0] != "0" else "1") + expected[1:]
    run = tsa._verify if archived else tsa.verify
    result = run(
        bytes(row["query_der"]),
        bytes(row["response_der"]),
        expected,
        datetime.fromisoformat(view["received_at"]),
        **({"archived_at": datetime.fromisoformat(row["verification"]["verified_at"])} if archived else {}),
    )
    require(
        all(result[k] == v for k, v in row["verification"].items() if k != "verified_at"),
        409,
        "PROOF_CHANGED",
    )
    return result


def detail(c, env, eid):
    view = source(c, env, eid)
    pending = outstanding(c)
    result = dict(
        sources=list(dict.fromkeys([*pending, *available(c), eid])),
        outstanding=pending,
        selected=eid,
        source=view,
        state="INTERNAL_ONLY",
        attempts=0,
        proof=None,
        reason=None,
        request_id=None,
        history=[],
        simulated=True,
        third_party=False,
        rotation=rotation_check(env.timeproof.legacy) if eid == DEMO_ID else None,
    )
    row = c.execute(LOOKUP, (eid,)).fetchone()
    if row:
        check_source(row, view)
        result.update(
            state=row["state"],
            reason=row["reason"],
            attempts=row["attempts"],
            request_id=str(row["request_id"]),
        )
        if row["state"] == "VERIFIED_SIMULATION":
            try:
                result.update(proof=validate_stored(env, row, view))
            except Problem as exc:
                result.update(state="RECHECK_REQUIRED", reason=exc.code, proof=None)
        result["history"] = [
            dict(action=a["action"], at=utc(a["recorded_at"]), **a["details"])
            for a in c.execute(
                """select recorded_at,action,details from p3_timeproof_event where shop_id='SHOP-A' and source_id=%s
                order by recorded_at desc limit 8""",
                (eid,),
            ).fetchall()
        ]
    return result


def event(c, x, eid, idem, action, fingerprint, details):
    c.execute(
        """insert into p3_timeproof_event (tenant_id,shop_id,source_id,actor_id,idem,action,body_hash,details)
        values(%s,'SHOP-A',%s,%s,%s,%s,%s,%s)""",
        (x.tenant, eid, x.actor, idem, action, fingerprint, Jsonb(details)),
    )
    audit.append(c, x, "P3_TSA_" + action.upper(), eid, details)


def command(c, x, env, data, idem):
    action, eid = data.get("action"), data.get("evidence_id")
    require(
        set(data) == {"action", "evidence_id"}
        and isinstance(eid, str)
        and len(eid) <= 64
        and action in ("submit", "timeout", "retry", "verify", "mismatch"),
        422,
        "TSA_ACTION",
    )
    sig = digest(data)
    for tag in ("idem:" + x.actor + idem, "job:" + eid):
        c.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))", ("p3tsa:" + tag,))
    prior = c.execute(
        "select body_hash from p3_timeproof_event where actor_id=%s and idem=%s", (x.actor, idem)
    ).fetchone()
    if prior:
        require(prior["body_hash"] == sig, 409, "IDEMPOTENCY_REUSE")
        return detail(c, env, eid)
    view = source(c, env, eid)
    row = c.execute(LOOKUP + " for update", (eid,)).fetchone()
    details = {}
    if action in ("submit", "timeout"):
        require(not row, 409, "REQUEST_EXISTS")
        pending = action == "timeout"
        c.execute(
            """insert into p3_timeproof(tenant_id,shop_id,source_id,evidence_id,manifest_version,digest,receipt_id,
           request_id,policy,query_der,state,attempts,actor_id,reason) values(%s,'SHOP-A',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                x.tenant,
                eid,
                view["evidence_id"],
                view["manifest_version"],
                view["manifest_sha256"],
                view["receipt_id"],
                str(uuid4()),
                POLICY,
                query(view["manifest_sha256"]),
                "TSA_PENDING" if pending else "QUEUED",
                int(pending),
                x.actor,
                "TSA_TIMEOUT" if pending else None,
            ),
        )
        details["result"] = "TSA_PENDING" if pending else "QUEUED"
    elif action == "retry":
        require(row and row["state"] in ("FAILED", "TSA_PENDING"), 409, "TSA_NOT_RETRYABLE")
        check_source(row, view)
        c.execute(
            "update p3_timeproof set state='QUEUED',actor_id=%s,reason=null where request_id=%s",
            (x.actor, row["request_id"]),
        )
        details["result"] = "QUEUED"
    else:
        require(row, 409, "NO_PROOF")
        if action == "mismatch":
            validate_stored(env, row, view)
            try:
                validate_stored(env, row, view, True)
            except Problem as exc:
                require(exc.code == "TSA_DIGEST", 409, exc.code)
                details["result"] = "TSA_DIGEST"
            else:
                raise Problem(500, "INVALID_DEMO")
        else:
            validate_stored(env, row, view)
            details["result"] = "RECHECKED"
    event(c, x, eid, idem, action, sig, details)
    return detail(c, env, eid)


def worker_scope(c, row):
    gate(c, "SHOP-A", "read")
    gate(c, "SHOP-A", "workers")
    actor = uow.Context("DEMO", row["actor_id"], str(uuid4()))
    require(
        any(s["shop_id"] == "SHOP-A" and s["warehouse_id"] == "WH1" for s in scopes(c, actor, LEADS)),
        403,
        "SOURCE_REVOKED",
    )


def current_tsa(env):
    """Both the isolated probe and worker run under the persistent workspace lock."""
    if getattr(env, "persistent", False) and now() >= env.timeproof.tsa.crl.next_update_utc:
        env.timeproof.tsa = env.durable_key.renew()
    return env.timeproof.tsa


def run_once(env):
    """A stale worker cannot publish after its lease has been acquired by a second worker."""
    from pilot.fault_runtime import blocked, signal

    if blocked(env, "stamp"):
        return False
    db = env.app.state.db
    lease = str(uuid4())
    with db.transaction("DEMO") as c:
        row = c.execute("""select * from p3_timeproof where state='QUEUED' and shop_id='SHOP-A'
            and (leased_until is null or leased_until<clock_timestamp())
            order by created_at limit 1 for update skip locked""").fetchone()
        if not row:
            return False
        eid = row["source_id"]
        c.execute(
            """update p3_timeproof set lease=%s,leased_until=clock_timestamp()+interval '30 seconds',
            attempts=attempts+1 where request_id=%s""",
            (lease, row["request_id"]),
        )
    tsa: TimeProofProvider = current_tsa(env)
    state = "FAILED"
    reason = None
    payload = None
    archive: list[bytes | None] = [None] * 4
    try:
        with db.transaction("DEMO") as c:
            worker_scope(c, row)
            view = source(c, env, eid)
            check_source(row, view)
        tsq = bytes(row["query_der"])
        tsr = tsa.issue(tsq)
        verified = tsa.verify(tsq, tsr, row["digest"], datetime.fromisoformat(view["received_at"]))
        require(verified.get("verified") is True, 409, "TSA_INVALID")
        payload = Jsonb(verified)
        authority = env.timeproof.tsa
        archive = [
            tsr,
            authority.signer.public_bytes(DER),
            authority.root.public_bytes(DER),
            authority.crl.public_bytes(DER),
        ]
        state = "VERIFIED_SIMULATION"
    except (TimeoutError, ConnectionError):
        state, reason = "TSA_PENDING", "TSA_TIMEOUT"
    except Problem as exc:
        reason = exc.code
    with db.transaction("DEMO") as c:
        saved = c.execute(LOOKUP + " for update", (eid,)).fetchone()
        if not saved or str(saved["lease"]) != lease or saved["state"] != "QUEUED":
            return False
        if state == "VERIFIED_SIMULATION":
            try:
                worker_scope(c, saved)
                check_source(saved, source(c, env, eid))
            except Problem as exc:
                state, reason, payload, archive = "FAILED", exc.code, None, [None] * 4
        c.execute(
            """update p3_timeproof set state=%s,reason=%s,response_der=%s,issuer_der=%s,
            root_der=%s,crl_der=%s,verification=%s,lease=null,leased_until=null where request_id=%s""",
            (state, reason, *archive, payload, row["request_id"]),
        )
        x = uow.Context("DEMO", "tsa-worker", str(uuid4()))
        event(c, x, eid, lease, "issue", digest([eid, lease]), dict(result=reason or state))
    if reason and reason.startswith("TSA_"):
        signal(env, "stamp")
    return True


def bundle(env, c, x, eid):
    row = c.execute(LOOKUP, (eid,)).fetchone()
    require(row, 404, "NOT_VISIBLE")
    view = source(c, env, eid)
    proof = validate_stored(env, row, view)
    audit.append(c, x, "P3_TSA_EXPORT", eid, dict(response=proof["response_sha256"]))
    data = BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as z:
        for name, key in [
            ("request.tsq", "query_der"),
            ("response.tsr", "response_der"),
            ("root.der", "root_der"),
            ("signer.der", "issuer_der"),
            ("simulation.crl", "crl_der"),
        ]:
            z.writestr(name, bytes(row[key]))
        from cryptography import x509

        z.writestr("root.pem", x509.load_der_x509_certificate(bytes(row["root_der"])).public_bytes(PEM))
        z.writestr(
            "verification.json",
            json.dumps(
                dict(
                    source=view,
                    verification=proof,
                    original_verification=row["verification"],
                    request_id=str(row["request_id"]),
                    object_version=1,
                ),
                ensure_ascii=False,
                indent=2,
            ),
        )
    return Response(
        data.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=simulated-timestamp.zip"},
    )


def install(env):
    env.timeproof = SimpleNamespace(
        started=datetime.fromisoformat(env.durable_key.values["since"])
        if getattr(env, "persistent", False)
        else now(),
        legacy=env.durable_key.legacy() if getattr(env, "persistent", False) else old_station(),
        tsa=env.durable_key.timestamp() if getattr(env, "persistent", False) else Simulation(),
    )

    @env.app.get(PATH)
    def read(request: Request, evidence_id: str = DEMO_ID):
        with scope(env, request, STAFF) as (c, x, idem):
            return detail(c, env, evidence_id)

    @env.app.post(PATH)
    def submit(request: Request, data: dict):
        with scope(env, request, LEADS, write=True) as (c, x, idem):
            return command(c, x, env, data, idem)

    @env.app.get(PATH + "/{eid}/bundle")
    def export(request: Request, eid: str):
        with scope(env, request, LEADS) as (c, x, idem):
            return bundle(env, c, x, eid)

"""H06. Reconcile a sealed point against its witness, then against the current installation."""

import base64
import hashlib
import time
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from core.common import Problem, digest, now, require, utc
from pilot import persist_archive as archive
from pilot.continuity_samples import OUTCOMES, SCENARIOS, rehearse
from pilot.persist_check import comparable, crosscheck, idle
from pilot.verify_report import sign

VERSION = "continuity/1"
CATEGORIES = ("orders", "cases", "evidence", "receipts", "assets", "holds", "exports", "edge")
ACTIONS = {"inspect", "review", "report", "check_failed", "protect", "resolve"}


def pin(env):
    return hashlib.sha256(env.anchor_sign.public_key().public_bytes_raw()).hexdigest()


def configure(repo, folder):
    saved = repo.data.get("witness_dir")
    requested = Path(folder) if folder else None
    if requested:
        require(requested.is_absolute(), 409, "WITNESS_LOCATION")
        archive.safe(requested)
        requested = requested.resolve()
        require(not saved or requested == Path(saved), 409, "WITNESS_LOCATION")
        for other in (repo.home, repo.base.parent.resolve()):
            require(
                not (requested.is_relative_to(other) or other.is_relative_to(requested)),
                409,
                "WITNESS_LOCATION",
            )
        if not saved:
            default = repo.home / "witness"
            require(not default.exists(), 409, "WITNESS_LOCATION")
            repo.data["witness_dir"] = str(requested)
            repo.save()
    base = Path(repo.data.get("witness_dir", repo.home / "witness"))
    archive.safe(base)
    repo.witness = base / archive.valid_id(repo.data["install"])


def location(repo, point):
    archive.safe(repo.witness.parent)
    archive.safe(repo.witness)
    path = repo.witness / (archive.valid_id(point["id"]) + ".seal")
    archive.safe(path)
    return path


def baseline(repo, point, env, rows):

    public = pin(env)
    require(public == repo.data.setdefault("anchor_pin", public), 409, "UNTRUSTED_KEY")
    require(
        not any(row["corrupt"] for group in rows.values() for row in group.values()), 409, "OBJECT_DAMAGED"
    )
    doc = dict(
        format="inventory/1",
        install=repo.data["install"],
        id=point["id"],
        at=point["at"],
        generation=point["generation"],
        epoch=point["epoch"],
        checks=point["checks"],
        inventory=rows,
    )
    return sign(env.anchor_sign, doc)


def publish(repo, point, packet):
    dest = location(repo, point)
    require(not dest.exists(), 409, "BASELINE_INVALID")
    archive.store(dest, repo.key, "witness/" + point["id"], packet)
    point["witness"] = packet["sha256"]
    load(repo, point)


def load(repo, point):
    p = location(repo, point)
    require(point.get("witness") and p.is_file(), 409, "BASELINE_MISSING")
    try:
        packet = archive.read(p, repo.key, "witness/" + point["id"])
        public = bytes.fromhex(packet["public_key"])
        doc = packet["report"]
        require(
            hashlib.sha256(public).hexdigest() == repo.data["anchor_pin"] == packet["fingerprint"]
            and packet["sha256"] == digest(doc) == point["witness"]
            and doc["format"] == "inventory/1"
            and doc["install"] == repo.data["install"]
            and all(doc[k] == point[k] for k in ("id", "at", "generation", "epoch", "checks"))
            and set(doc["inventory"]) == set(CATEGORIES),
            409,
            "BASELINE_INVALID",
        )
        Ed25519PublicKey.from_public_bytes(public).verify(
            bytes.fromhex(packet["signature"]), bytes.fromhex(packet["sha256"])
        )
        return doc["inventory"]
    except Exception as error:
        raise Problem(409, "BASELINE_INVALID") from error


def compare_restored(repo, point, env):
    from pilot.continuity_inventory import diff, inventory

    require(pin(env) == repo.data["anchor_pin"], 409, "UNTRUSTED_KEY")
    return diff(load(repo, point), inventory(env))


def samples(rows):
    def group(kind, collection):
        return dict(kind=kind, total=len(collection), checked=sum(not x["corrupt"] for x in collection))

    return [
        group("order", list(rows["orders"].values())),
        group("return", list(rows["cases"].values())),
        group("shipment", [x for x in rows["evidence"].values() if x["purpose"] == "SHIPMENT"]),
        group("receiving", [x for x in rows["evidence"].values() if x["purpose"] == "RETURN"]),
    ]


def scope(differences, rows):
    stations = set()
    affected = set()
    for d in differences:
        if d.get("station"):
            stations.add(d["station"])
        if d.get("evidence_id"):
            affected.add(d["evidence_id"])
        if d["kind"] in ("orders", "cases"):
            field = "order_id" if d["kind"] == "orders" else "return_id"
            affected.update(eid for eid, x in rows["evidence"].items() if x.get(field) == d["id"])
    for eid in affected:
        station = rows["evidence"].get(eid, {}).get("station")
        if station:
            stations.add(station)
    # A freeze changes evidence.version but not the signed receipt or its original objects.
    damaged = {
        d.get("evidence_id")
        for d in differences
        if d["kind"] == "assets" or (d["kind"] == "evidence" and d["issue"] in ("MISSING", "CORRUPT"))
    }
    invalid = {d["id"] for d in differences if d["kind"] == "receipts"}
    missing = sorted(
        rid for rid, x in rows["receipts"].items() if rid in invalid or x["evidence_id"] in damaged
    )
    return sorted(stations), missing


def assemble(repo, r, actor, test, witness, current, live, ledger):
    from pilot.continuity_inventory import diff, inventory
    from pilot.continuity_replay import replay

    require(
        test.restored and not hasattr(test, "repo") and pin(test) == repo.data["anchor_pin"],
        409,
        "NOT_ISOLATED",
    )
    before = inventory(test)
    errors = diff(witness, before)
    checked = crosscheck(test)
    require(comparable(checked) == comparable(r["checks"]), 409, "RECOVERY_MISMATCH")
    # No business listener exists on the recovered cluster. Apply restrictions only there.
    applied = replay(test, ledger)
    after = inventory(test)
    issues = errors + diff(live, after) + applied["unresolved"]
    differences = list({digest(item): item for item in issues}.values())
    scenarios = rehearse(
        test,
        after,
        live,
        not differences
        and current
        and checked["audit"] == checked["anchored"]
        and not repo.data.get("protection"),
    )
    for scenario in scenarios:
        if scenario["status"] == "MISMATCH":
            item = after["exports"][scenario["export_id"]]
            differences.append(
                dict(
                    kind="exports",
                    id=scenario["export_id"],
                    issue="MISMATCH",
                    evidence_id=item["evidence_id"],
                    station=item["station"],
                )
            )
    stations, lost = scope(differences, live)
    return dict(
        format=VERSION,
        id=r["id"],
        run_id=uuid4().hex,
        actor=actor,
        at=utc(now()),
        simulated=True,
        field_signed=False,
        production_open=False,
        isolated=True,
        review=None,
        current=current,
        consistent=not errors,
        audit=checked["audit"],
        anchored=checked["anchored"] == checked["audit"] and checked["audit"] > 0,
        head=checked["head"],
        counts={k: len(before[k]) for k in CATEGORIES},
        differences=differences,
        lost_receipts=lost,
        blocked_stations=stations,
        replay=dict(
            holds=applied["holds"],
            revocations=applied["revocations"],
            restricted=applied["restricted"],
            unresolved=len(applied["unresolved"]),
        ),
        samples=samples(before),
        scenarios=scenarios,
        baseline_sha256=r["witness"],
        observed_sha256=digest(live),
        restricted_sha256=digest(ledger),
        recovered_sha256=digest(after),
        generation=repo.data["active"],
        epoch=repo.data["epoch"],
        snapshot_at=r["at"],
        snapshot_age_s=max(0, round((now() - datetime.fromisoformat(r["at"])).total_seconds(), 3)),
    )


def protect(repo, live):
    # Never take an active station out of service merely because an old point has fewer rows.
    from pilot.continuity_inventory import diff

    faults = diff(live, live)
    if not faults:
        return
    sites, _ = scope(faults, live)
    old = repo.data.get("protection") or {}
    stations = sorted(set(sites).union(old.get("stations", [])))
    if not old or stations != old["stations"] or old.get("digest") != digest(faults):
        repo.data["protection"] = dict(
            id=uuid4().hex,
            at=old.get("at", utc(now())),
            stations=stations,
            count=len(faults),
            digest=digest(faults),
            items=[dict(kind=x["kind"], id=x["id"]) for x in faults],
        )
        repo.event("protect", reason=",".join(stations) or "OBJECT_DAMAGED")


def enforce(repo, station, path, method, *, action=None):
    import re

    incident = repo.data.get("protection")
    if not incident:
        return
    post = method == "POST"
    # Policy has already authorized the caller. Keep revocation and receipt lookup available
    # without allowing a new grant, preview, approval or submission.
    if path.startswith("/v1/exports"):
        allowed = (method == "GET" and re.fullmatch(r"/v1/exports/[^/]+", path)) or (
            post and re.fullmatch(r"/v1/exports/[^/]+/revocations", path)
        )
        require(bool(allowed), 409, "RECONCILIATION_HOLD")
        return
    if post and path == "/appeal/actions":
        require(action in ("REJECT", "REVOKE", "RECONCILE", "CORRECT"), 409, "RECONCILIATION_HOLD")
        return
    # Existing recordings can still be sealed. Cross-station material stays unavailable.
    scan = post and (path == "/v1/shifts" or path.startswith("/edge/v1/scans"))
    distribution = (
        path.startswith(("/v1/downloads/", "/appeal/download/", "/appeal/preview"))
        or (path.startswith("/v2/returns/") and "/assist/photos/" in path)
        or (post and (path == "/appeal/grant" or path.endswith("/view-grants")))
        or (post and path == "/appeal/reading" and action != "CANCEL")
    )
    require(not (scan and station in incident["stations"] or distribution), 409, "RECONCILIATION_HOLD")


def _commit_field(repo, record, key, value, action, actor, ident, reason):
    # Commit this decision with its event, preserving any independently detected hold.
    existed = key in record
    previous = record.get(key)
    record[key] = value
    try:
        repo.event(action, actor, ident, reason)
    except Exception:
        if existed:
            record[key] = previous
        else:
            record.pop(key)
        raise


def resolve(repo, r, doc, user, b):
    from pilot.continuity_inventory import inventory
    from pilot.persist_service import validate_reason

    hazard = repo.data.get("protection")
    require(hazard and hazard["id"] == b["incident_id"] == doc.get("incident_id"), 409, "NEWER_STATE")
    reason = validate_reason(b["reason"])
    require(
        doc["review"]
        and doc["review"]["actor"] == user["username"]
        and doc["review"]["revision"] == user["revision"],
        403,
        "REVIEW_REQUIRED",
    )
    require(
        repo.admin_valid(dict(username=doc["actor"], revision=doc["actor_revision"])), 409, "NEWER_STATE"
    )
    require(
        not doc["stale"]
        and doc["current"]
        and doc["consistent"]
        and doc["anchored"]
        and not doc["differences"]
        and not doc["replay"]["unresolved"],
        409,
        "NEWER_STATE",
    )
    idle(repo.env)
    repo.verify(r)
    original = load(repo, r)
    live = inventory(repo.env)
    require(
        all(item["id"] in live[item["kind"]] for item in hazard["items"])
        and digest(live) == doc["observed_sha256"] == digest(original),
        409,
        "NEWER_STATE",
    )
    crosscheck(repo.env)
    _commit_field(repo, repo.data, "protection", None, "resolve", user["username"], r["id"], reason)


def inspect(repo, r, user):
    from pilot.continuity_inventory import inventory
    from pilot.continuity_replay import capture
    from pilot.persist_check import check_accounts
    from pilot.persist_service import open_generation

    env = repo.env
    require(not repo.pending(), 409, "PENDING_CHANGE")
    idle(env)
    start = time.monotonic()
    witness = load(repo, r)
    current = repo.eligible(r)
    live = inventory(env)
    protect(repo, live)
    ledger = capture(env)
    with repo.scratch() as dest:
        repo.verify(r, dest)
        check_accounts(dest / "accounts.sqlite3", repo.data["install"])
        isolated = dest / "trial"
        isolated.mkdir()
        (dest / "business").rename(isolated / "business")
        with open_generation(isolated, repo.key, repo.data["password"], restore=dest / "postgres") as test:
            result = assemble(repo, r, user["username"], test, witness, current, live, ledger)
    result["seconds"] = round(time.monotonic() - start, 3)
    result["actor_revision"] = user["revision"]
    result["incident_id"] = (repo.data.get("protection") or {}).get("id")
    _commit_field(repo, r, "reconciliation", result, "inspect", user["username"], r["id"], result["run_id"])


def view(repo, r):
    result = r.get("reconciliation")
    if result is None:
        return None
    return result | dict(
        stale=repo.data["active"] != result["generation"] or repo.data["epoch"] != result["epoch"]
    )


def state(repo):
    points = []
    for p in repo.data["backups"]:
        row = {k: p[k] for k in ("id", "at", "kind")}
        row.update(
            available=bool(
                p.get("witness")
                and location(repo, p).is_file()
                and (repo.base / p["id"] / "index").is_file()
            ),
            eligible=repo.eligible(p),
            result=view(repo, p),
        )
        points.append(row)
    return dict(
        active=repo.data["active"],
        simulated=True,
        external=repo.external,
        external_witness=bool(repo.data.get("witness_dir")),
        fingerprint=pin(repo.env),
        points=points,
        protection={k: v for k, v in repo.data["protection"].items() if k != "items"}
        if repo.data.get("protection")
        else None,
        events=[x for x in repo.data["events"] if x["action"] in ACTIONS][:100],
    )


def report(repo, r):
    result = view(repo, r)
    require(result is not None and result["review"], 409, "REVIEW_REQUIRED")
    require(pin(repo.env) == repo.data["anchor_pin"], 409, "UNTRUSTED_KEY")
    packet = sign(repo.env.anchor_sign, result)
    for name in ("public_key", "signature"):
        packet[name + "_b64"] = base64.b64encode(bytes.fromhex(packet[name])).decode("ascii")
    return packet


def validate(packet):
    doc = packet["report"]
    for field in ("signature", "public_key"):
        require(
            base64.b64decode(packet[field + "_b64"], validate=True) == bytes.fromhex(packet[field]),
            409,
            "SIGNATURE",
        )
    require(
        doc["isolated"] is doc["simulated"] is True
        and doc["field_signed"] is doc["production_open"] is False
        and doc["review"]
        and doc["review"]["actor"] != doc["actor"]
        and set(doc["counts"]) == set(CATEGORIES)
        and [x["kind"] for x in doc["samples"]] == ["order", "return", "shipment", "receiving"]
        and [x["kind"] for x in doc["scenarios"]] == list(SCENARIOS)
        and all(
            x["status"] in OUTCOMES
            and x["candidates"] >= 0
            and (x["status"] == "EMPTY") == (x["candidates"] == 0)
            and (x["status"] not in ("READY", "PREVIEW_ONLY") or x["export_id"] and x["snapshot_sha256"])
            for x in doc["scenarios"]
        )
        and all(0 <= x["checked"] <= x["total"] for x in doc["samples"]),
        409,
        "SCOPE",
    )


def handle(repo, req, user, b):
    from pilot.persist_service import validate_reason

    require("accounts" in user["permissions"] and user["roles"] == ["ADMIN"], 403, "ACCOUNT_DENIED")
    if req.method == "GET" and req.url.path == "/continuity/state":
        return state(repo)
    require(req.method == "POST" and req.url.path == "/continuity/actions", 422, "FIELDS")
    op = b.get("action")
    require(isinstance(op, str) and op in ("inspect", "review", "report", "resolve"), 422, "FIELDS")
    fields = {"action", "id"}
    if op != "inspect":
        fields.add("run_id")
    if op in ("review", "resolve"):
        fields.add("reason")
    if op == "resolve":
        fields.add("incident_id")
    require(set(b) == fields, 422, "FIELDS")
    r = repo.get(b["id"])
    actor = user["username"]
    try:
        if op == "inspect":
            inspect(repo, r, user)
        else:
            doc = view(repo, r)
            require(doc and b["run_id"] == doc["run_id"], 409, "NEWER_STATE")
            if op == "resolve":
                resolve(repo, r, doc, user, b)
                return state(repo)
            if op == "report":
                packet = report(repo, r)
                repo.event("report", actor, r["id"], doc["run_id"])
                return packet
            require(not doc["review"], 409, "REVIEWED")
            require(actor != doc["actor"], 403, "SAME_OPERATOR")
            require(
                not doc["stale"]
                and repo.admin_valid(dict(username=doc["actor"], revision=doc["actor_revision"])),
                409,
                "NEWER_STATE",
            )
            reason = validate_reason(b["reason"])
            idle(repo.env)
            load(repo, r)
            repo.verify(r)
            from pilot.continuity_inventory import inventory

            rows = inventory(repo.env)
            protect(repo, rows)
            require(doc["observed_sha256"] == digest(rows), 409, "NEWER_STATE")
            review = dict(actor=actor, reason=reason, at=utc(now()), revision=user["revision"])
            _commit_field(repo, r["reconciliation"], "review", review, "review", actor, r["id"], reason)
        return state(repo)
    except Problem as exc:
        repo.event("check_failed", actor, r["id"], exc.code)
        raise
    except Exception as error:
        repo.event("check_failed", actor, r["id"], type(error).__name__)
        raise Problem(409, "RECOVERY_FAILED") from error

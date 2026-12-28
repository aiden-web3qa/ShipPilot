"""Offline, internal-only reproduction of up to one distinct export per business scenario."""

from copy import copy
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg
from psycopg.rows import dict_row

from core import cases, grants
from core.common import Problem, now, require
from worker.bundle import verify

SCENARIOS = ("normal", "refund", "corrected", "history")
OUTCOMES = ("EMPTY", "NO_EXPORT", "RESTRICTED", "PREVIEW_ONLY", "READY", "MISMATCH")


def category(rows, case, sources):
    if any(row["corrected"] for row in sources):
        return "corrected"
    if len(rows["orders"][case["order_id"]]["versions"]) > 1:
        return "history"
    return "refund" if case["kind"] == "REFUND_ONLY" else "normal"


def _rebuild(env, job):
    # Render in an ephemeral subdirectory. The queue, real output and download grants stay untouched.
    with TemporaryDirectory(dir=env.exports.root) as folder:
        renderer = copy(env.exports)
        renderer.root = Path(folder)
        state, ref, sha, flags = renderer.build(job["snapshot"])
        require(state == job["status"] and flags == job["blocking_reasons"], 409, "RENDER_MISMATCH")
        trial = dict(job, output_ref=ref, zip_sha256=sha)
        png = renderer.read(trial, "png")
        require(png == env.exports.read(job, "png"), 409, "RENDER_MISMATCH")
        # PDF container dates vary. The template is a single raster page; compare its PNG and
        # verify both signed packages, then compare all non-PDF entries and report provenance.
        renderer.read(trial, "pdf")
        if state == "READY":

            def projection(engine, record):
                data = verify(engine.read(record, "zip"), engine.key.public_key())
                for entry in data["files"]:
                    if entry["name"] == "report.pdf":
                        entry.pop("bytes")
                        entry.pop("sha256")
                return data

            require(projection(renderer, trial) == projection(env.exports, job), 409, "RENDER_MISMATCH")
        return state


def _check(env, c, rows, live, export_id, permitted):
    item = rows["exports"][export_id]
    rid = item["return_id"]
    case = rows["cases"][rid]
    order = case["order_id"]
    if not (
        permitted
        and item["status"] in ("PREVIEW_ONLY", "READY")
        and item["expires_at"]
        and datetime.fromisoformat(item["expires_at"]) > now()
    ):
        return "RESTRICTED"
    for name, keys in (
        ("cases", [rid]),
        ("orders", [order]),
        ("exports", [export_id]),
        ("evidence", item["evidence_ids"]),
    ):
        if any(rows[name][key] != live[name].get(key) or rows[name][key]["corrupt"] for key in keys):
            return "RESTRICTED"
    if any(x["active"] and x["evidence_id"] in item["evidence_ids"] for x in rows["holds"].values()):
        return "RESTRICTED"
    job = grants.find(c, export_id)
    snap = job["snapshot"]
    if job["purpose"] != "INTERNAL" or snap["purpose"] != "INTERNAL":
        return "RESTRICTED"
    r = cases.case(c, rid, lock=False)
    if (
        not grants.valid(c, r, snap)
        or not c.execute(
            """select 1 from role_scope
          where tenant_id='DEMO' and actor_id=%s and shop_id=%s and role_code in ('APPEAL','SUPERVISOR')
          and revoked_at is null and expires_at>now()""",
            (snap["actor"], snap["shop"]),
        ).fetchone()
    ):
        return "RESTRICTED"
    if not snap["sources"]:
        return "NO_EXPORT"
    for source in snap["sources"]:
        eid = source["eid"]
        evidence = rows["evidence"][eid]
        if not source["verified"] or not evidence["receipt_id"]:
            return "RESTRICTED"
        require(
            evidence["order_id"] == order
            and source["mapping"] == evidence["mapping_version"]
            and source["sha"] == evidence["manifest_sha256"],
            409,
            "SOURCE_CHANGED",
        )
        objects = [a for a in rows["assets"].values() if a["evidence_id"] == eid]
        require(len(objects) == len(source["objects"]) > 0, 409, "SOURCE_CHANGED")
        for obj, original in zip(source["objects"], sorted(objects, key=lambda x: x["seq"]), strict=True):
            require(
                all(
                    obj[key] == original[key]
                    for key in ("asset_id", "role", "sha256", "bytes", "object_ref", "version_id")
                ),
                409,
                "SOURCE_CHANGED",
            )
    return _rebuild(env, job)


def rehearse(env, rows, live, permitted):
    require(
        getattr(env, "restored", False)
        and not hasattr(env, "repo")
        and env.app.state.db.pool.closed
        and getattr(env, "pilot_paused", False),
        409,
        "NOT_ISOLATED",
    )
    result: dict[str, dict] = {
        kind: dict(kind=kind, status="EMPTY", candidates=0, export_id="", snapshot_sha256="")
        for kind in SCENARIOS
    }
    candidates: dict[str, list[str]] = {k: [] for k in SCENARIOS}
    by_case: dict[str, list[str]] = {}
    for eid, job in rows["exports"].items():
        by_case.setdefault(job["return_id"], []).append(eid)
    by_order: dict[str, list[dict]] = {}
    for ev in rows["evidence"].values():
        by_order.setdefault(ev["order_id"], []).append(ev)
    for rid, case in rows["cases"].items():
        evidences = [
            e for e in by_order.get(case["order_id"], []) if not e["return_id"] or e["return_id"] == rid
        ]
        kind = category(rows, case, evidences)
        result[kind]["candidates"] += 1
        result[kind]["status"] = "NO_EXPORT"
        for eid in by_case.get(rid, []):
            job = rows["exports"][eid]
            if kind == "corrected" and not any(
                rows["evidence"][e]["corrected"] for e in job["evidence_ids"]
            ):
                continue
            candidates[kind].append(eid)
    with psycopg.connect(env.owner, row_factory=dict_row) as c:
        # grants.valid takes FOR SHARE locks on evidence. Work on the isolated cluster
        # in one snapshot, and discard the entire transaction after checking.
        c.execute("set transaction isolation level repeatable read")
        c.execute("set local search_path=ship_p1,pg_catalog")
        c.execute("select set_config('app.tenant_id','DEMO',true)")
        for kind, choices in candidates.items():

            def rank(eid):
                job = rows["exports"][eid]
                return (
                    job["status"] == "READY",
                    job["status"] == "PREVIEW_ONLY",
                    job["expires_at"] or "",
                    eid,
                )

            for eid in sorted(choices, key=rank, reverse=True):
                item = result[kind]
                item.update(export_id=eid, snapshot_sha256=rows["exports"][eid]["snapshot_sha256"])
                try:
                    item["status"] = _check(env, c, rows, live, eid, permitted)
                except (Problem, ValueError, TypeError, KeyError, OSError):
                    item["status"] = "MISMATCH"
                if item["status"] not in ("RESTRICTED", "NO_EXPORT"):
                    break
        c.rollback()
    return list(result.values())

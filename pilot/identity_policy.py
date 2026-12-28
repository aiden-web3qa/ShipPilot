"""Exact, default-deny HTTP capabilities for the authenticated simulator."""

import re

import psycopg

from core.common import now, require, utc
from edge.runtime import transaction
from pilot import watch

STATIONS = {"ST-03": "shipping", "RC-02": "returns"}
DESKS = {"shipping", "returns", "service", "risk", "manage"}
GROUPS = {
    "shipping": "PACKER",
    "returns": "RECEIVER",
    "service": "REVIEWER",
    "risk": "REVIEWER",
    "appeal": "APPEAL",
    "manage": "SUPERVISOR",
    "approve": "SUPERVISOR",
    "ops": "OPS",
    "audit": "AUDITOR",
}
READ = {
    r"/workbench/cases(?:/[^/]+)?": "service risk approve",
    r"/workbench/management/state": "manage",
    r"/workbench/management/health": "ops",
    r"/workbench/management/audit": "audit",
    r"/v1/(?:binding-requests|evidence(?:/[^/]+)?)": "approve",
    r"/lab/desk": "approve",
    r"/v1/returns": "risk approve",
    r"/v1/exports/[^/]+": "approve",
    r"/v1/downloads/[^/]+": "approve originals",
    r"/appeal/(?:cases|state|report|preview)": "appeal approve",
    r"/appeal/download/[^/]+": "appeal",
    r"/v2/returns/[^/]+/assist(?:/events|/graph)?": "risk approve",
    r"/v2/returns/[^/]+/assist/history/[^/]+": "approve",
    r"/v2/returns/[^/]+/assist/photos/[^/]+": "originals",
}
WRITE = {
    r"/v1/orders/events": "shipping service",
    r"/v1/returns": "service",
    r"/v1/returns/[^/]+/outcomes": "risk",
    r"/v1/returns/[^/]+/view-grants": "originals",
    r"/v1/exports(?:/[^/]+/(?:grants|revocations))?": "approve",
    r"/v1/(?:parcels/lookup|evidence/[^/]+/(?:binding-requests|holds)|binding-requests/[^/]+/resolution|work/[^/]+/actions)": "approve",
    r"/workbench/management/actions": "manage",
    r"/shift/actions": "manage",
    r"/appeal/(?:grant|reading)": "appeal",
    r"/v2/returns/[^/]+/assist/(?:photos|confirm)": "risk",
    r"/v2/returns/[^/]+/assist/(?:graph|withdraw)": "approve",
}


def policy(req, b, perms):
    path = req.url.path
    verb = req.method
    require(verb in ("GET", "POST"), 403, "ACCESS_DENIED")
    post = verb == "POST"
    q = req.query_params
    action = b.get("action")
    station = ""
    local = False
    need = ""
    if path == "/v3/timeproof":
        require(
            (
                post
                and not q
                and set(b) == {"action", "evidence_id"}
                and action in ("submit", "retry")
                and isinstance(b.get("evidence_id"), str)
            )
            or (not post and set(q) <= {"evidence_id"} and len(q.multi_items()) <= 1),
            403,
            "ACCESS_DENIED",
        )
        need = "approve"
    elif path == "/workbench/handoffs":
        desk = b.get("desk") if post else q.get("desk")
        require(isinstance(desk, str) and desk in DESKS, 403, "WRONG_DESK")
        need = desk
        station = {"shipping": "ST-03", "returns": "RC-02"}.get(desk, "")
    elif path == "/floor/handover":
        need = "manage"
    elif (not post and path == "/floor/returns") or (
        post and re.fullmatch("/v1/returns/[^/]+/(receipts|inspections)", path)
    ):
        station = "RC-02"
        need = "returns"
    elif (
        path == "/lab/device"
        or (not post and path in ("/lab/archive", "/lab/offline"))
        or (post and re.fullmatch("/lab/archive/[^/]+", path))
    ):
        station = q.get("station")
        need = STATIONS.get(station, "")
    elif path == "/v1/shifts" and post:
        station = b.get("station_id")
        require(
            isinstance(station, str) and req.headers.get("x-station", station) == station, 403, "STATION"
        )
        need = STATIONS.get(station, "")
    elif (not post and re.fullmatch("/edge/v1/(station|sessions/[^/]+)", path)) or (
        post and re.fullmatch("/edge/v1/(scans(?:/[^/]+/accept)?|sessions/[^/]+/commands)", path)
    ):
        station = req.headers.get("x-station", "")
        need = STATIONS.get(station, "")
        local = path != "/edge/v1/station"
    elif post and re.fullmatch("/v1/returns/[^/]+/(reviews|amendments|facts)", path):
        if path.endswith("/facts"):
            need = "risk" if action == "RECORD" else "approve"
        elif action in ("APPROVE", "REOPEN"):
            need = "approve"
        elif action == "INSPECT_FIRST":
            need = "risk"
        elif action in ("REQUEST_INFO", "ESCALATE", "CANCEL", "ADD_EVIDENCE", "REPLACE_TRACKING"):
            need = "service risk"
    elif post and path == "/appeal/actions":
        need = "approve" if action in ("APPROVE", "REJECT") else "appeal"
    else:
        for pattern, rights in (WRITE if post else READ).items():
            if re.fullmatch(pattern, path):
                need = rights
                break
    require(set(need.split()).intersection(perms), 403, "ACCESS_DENIED")
    if path.startswith("/v2/") and "/photos/" in path:
        require("risk" in perms, 403, "ACCESS_DENIED")
    if path == "/lab/desk":
        require(not q.get("rid"), 403, "ACCESS_DENIED")
    if post and path == "/v1/exports":
        require(b.get("purpose") == "INTERNAL", 403, "ACCESS_DENIED")
    return station, local


def members(env, rights):
    return [
        r["username"]
        for r in env.accounts.directory()
        if r["enabled"]
        and not r["must_change"]
        and rights.intersection(r["permissions"])
        and not r["locked_until"]
        and (not r["expires_at"] or r["expires_at"] > utc(now()))
    ]


def project(env):
    # The temporary database is a projection. Only the server issues its private bearer credentials.
    with psycopg.connect(env.owner) as c:
        c.execute("set local search_path=ship_p1,pg_catalog")
        c.execute("delete from role_scope where tenant_id='DEMO'")
        c.execute("delete from source_scope where tenant_id='DEMO'")
        c.execute("delete from return_source where tenant_id='DEMO'")
        for row in env.accounts.directory():
            if not row["enabled"] or row["must_change"]:
                continue
            name = row["username"]
            roles = {GROUPS[p] for p in row["permissions"] if p in GROUPS}
            if roles.intersection({"PACKER", "REVIEWER"}):
                roles.add("ORDER_SOURCE")
                c.execute(
                    "insert into return_source values('DEMO',%s,'DEMO','SHOP-A','SYNTHETIC',true)", (name,)
                )
                c.execute("insert into source_scope values('DEMO',%s,'SYNTHETIC','DEMO','SHOP-A')", (name,))
            for role in roles:
                c.execute(
                    "insert into role_scope values('DEMO',%s,%s,'WH1','SHOP-A',%s,null)",
                    (name, role, row["expires_at"] or "2099-12-31T23:59:59Z"),
                )
    sync_owner(env)


def sync_owner(env):
    people = members(env, {"manage"})
    if not people:
        return
    with transaction(env.edge) as c:
        for station in STATIONS:
            st, events = watch.load(c, station)
            hand = st["handover"]
            if st["owner"] not in people or (hand and hand["to"] not in people):
                if st["owner"] not in people:
                    st["owner"] = people[0]
                st["handover"] = None
                if st["incident"] and st["incident"].get("claimed") not in people:
                    st["incident"]["claimed"] = None
                    watch.clear_check(st["incident"])
                watch.record(c, st, events, "system", "ACCOUNT_CHANGE", {"owner": st["owner"]})

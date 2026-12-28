"""Route the manual's V1.1 operations through the same transaction and audit boundary."""

from fastapi import Request
from starlette.concurrency import run_in_threadpool

from core import audit, cases, uow
from core.common import SPECS, decode, require, validate
from core.evidence.register import uuid_text
from core.identity import station_auth

OPERATIONS = set(
    """readEvents readCaseMaterials requestExport getExport requestView grantExport revokeExport recordDelivery setHold requestRelease confirmRelease requestBinding pendingBindings resolveBinding recordCustody receiveReturn submitInspection getInspection recordFact reviewCase amendCase recordOutcome assignWork listWork""".split()
)
PATHS = {}


def schema(d):
    return d["content"]["application/json"]["schema"]["$ref"].split("/")[-1]


for source in SPECS:
    for path, methods in source["paths"].items():
        for method, operation in methods.items():
            if operation["operationId"] in OPERATIONS:
                code, resp = next((n, v) for n, v in operation["responses"].items() if n.startswith("2"))
                PATHS[path] = (
                    operation["operationId"],
                    method,
                    int(code),
                    schema(operation["requestBody"]) if method == "post" else None,
                    schema(resp),
                )


def mount(app, dispatch):
    def register(path, op, verb, status):
        async def handler(request: Request):
            return await run_in_threadpool(
                dispatch,
                request,
                op,
                await request.body(),
                status,
                next(iter(request.path_params.values()), None),
            )

        app.add_api_route(path, handler, methods=[verb.upper()], operation_id=op)

    for path, (op, verb, status, _, _) in PATHS.items():
        register(path, op, verb, status)


def dispatch(db, deps, x, request, body, op, target, code):
    from core import binding, inspections, intake, outcome, retention, review

    _, method, _, input_name, output = next(row for row in PATHS.values() if row[0] == op)
    if target and op in {
        "setHold",
        "requestRelease",
        "confirmRelease",
        "requestBinding",
        "resolveBinding",
        "getInspection",
        "getExport",
        "grantExport",
        "revokeExport",
        "recordDelivery",
        "assignWork",
    }:
        uuid_text(target)
    if method == "get" or op == "listWork":
        with db.transaction(x.tenant) as c:
            if op == "readEvents":
                from core.feed import read

                result = read(c, x, request.query_params, True)
            elif op == "readCaseMaterials":
                from core.feed import materials

                result = materials(c, x, target)
            elif op == "getExport":
                from core.grants import get_export

                result = get_export(c, x, target)
            elif op == "getInspection":
                result = inspections.read(c, x, target)
            elif op == "pendingBindings":
                result = binding.pending(c, x, request.query_params)
            else:
                require(len(body) <= 2000000, 413, "BODY_LIMIT")
                params = decode(body)
                validate(input_name, params)
                result = review.work(c, x, params)
            validate(output, result)
            audit.append(c, x, "VIEW_" + op, target or "page", {})
            return result
    idem = request.headers.get("idempotency-key", "")
    require(0 < len(idem.strip()) <= 128 and len(body) <= 2000000, 422, "COMMAND_REQUIRED")
    data = decode(body)
    validate(input_name, data)
    if target:
        data["_target"] = target
    if op in ("requestExport", "requestView", "grantExport", "revokeExport", "recordDelivery"):
        from core.grants import execute

        return execute(db, deps, x, op, idem, data, output, code)
    handlers: dict = dict(
        setHold=retention.hold,
        requestRelease=retention.permit,
        confirmRelease=retention.confirm,
        requestBinding=binding.request,
        resolveBinding=binding.resolve,
        recordCustody=intake.custody,
        receiveReturn=intake.receive,
        submitInspection=inspections.submit,
        reviewCase=review.decide,
        amendCase=review.amend,
        recordOutcome=outcome.record,
        assignWork=review.assign,
        recordFact=review.fact,
    )

    def auth(c, ctx, b):
        if op in ("requestRelease", "confirmRelease", "recordCustody", "receiveReturn", "submitInspection"):
            st, _ = station_auth(c, ctx, b)
            if op in ("recordCustody", "receiveReturn", "submitInspection"):
                require(st["required_role"] == "RECEIVER", 403, "RECEIVER_ONLY")
                if target:
                    cases.case(c, target, cases.shops(c, x, ["RECEIVER"]), False)
            else:
                retention.owner(c, x, op, target)
            return st
        roles = (
            ["SUPERVISOR"]
            if op in ("requestBinding", "resolveBinding", "setHold")
            else ["REVIEWER", "SUPERVISOR"]
        )
        if op == "recordOutcome":
            roles = ["ORDER_SOURCE"] if b["source"] == "PLATFORM" else ["SUPERVISOR"]
        rights = cases.shops(c, x, roles)
        if op in ("recordOutcome", "reviewCase", "amendCase", "recordFact"):
            cases.case(c, target, rights, False)
        if op in ("requestBinding", "resolveBinding", "setHold"):
            binding.authorize(c, x, op, target, b, rights)
        if op == "assignWork":
            review.visible_task(c, x, target, rights)
        return rights

    def apply(c, ctx, b, a):
        return (
            handlers[op](c, ctx, b, a, deps)
            if op in ("requestRelease", "confirmRelease")
            else handlers[op](c, ctx, b, a)
        )

    def replay(c, ctx, b, a, prior):
        if op in ("requestRelease", "confirmRelease"):
            return apply(c, ctx, b, a).data
        if op in ("requestBinding", "resolveBinding"):
            return binding.replay(c, ctx, prior, a)
        return prior

    return uow.execute(db, x, op, idem, data, output, code, auth, apply, replay)

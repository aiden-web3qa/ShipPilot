"""Lab-only staff guard. Existing v1 privileges remain necessary and independent."""

from contextlib import contextmanager
from uuid import uuid4

from core.common import Problem, require
from core.evidence.register import uuid_text
from core.grants import gate
from core.identity import scopes
from core.uow import denied


@contextmanager
def scope(env, request, roles, write=False):
    trace = str(uuid4())
    request.state.request_id = trace
    x = env.deps.identity.verify(request, trace)
    db = env.app.state.db
    try:
        require(x.tenant == "DEMO", 404, "NOT_VISIBLE")
        require(request.headers.get("x-contract-version") == "1.1", 422, "CONTRACT_VERSION")
        idem = uuid_text(request.headers.get("idempotency-key", "")) if write else ""
        with db.transaction(x.tenant) as c:
            matched = scopes(c, x, roles)
            require(
                any(t["shop_id"] == "SHOP-A" and t["warehouse_id"] == "WH1" for t in matched),
                404,
                "NOT_VISIBLE",
            )
            gate(c, "SHOP-A", "read")
            if write:
                gate(c, "SHOP-A", "write")
            yield c, x, idem
    except Problem as e:
        if e.status in (403, 404):
            denied(db, x, e.code)
        raise

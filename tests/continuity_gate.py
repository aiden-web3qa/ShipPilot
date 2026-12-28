"""Exercise the same authenticated routing and protection checks as the local console."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from starlette.requests import Request

from core.common import Problem
from pilot.identity import Gateway

EXPORT = "/v1/exports/e"
PHOTO = "/v2/returns/c/assist/photos/t"


def dispatch(method, path, action, perms, active=True):
    repo = SimpleNamespace(data={"protection": {"stations": ["ST-03"]} if active else None}, change=Mock())
    user = dict(username="operator", permissions=perms, must_change=False)
    accounts = SimpleNamespace(principal=Mock(return_value=user))
    env = SimpleNamespace(accounts=accounts, repo=repo, boot="test", headers=Mock(return_value={}))
    req = Request(dict(type="http", method=method, path=path, query_string=b"", headers=[]))
    body = {} if action is None else {"action": action}
    assert Gateway(None, env).handle(req, body) is None
    assert req.state.principal == user
    assert repo.change.call_count == int(
        method == "POST" or path.startswith(("/v1/downloads/", "/appeal/download/"))
    )


@pytest.mark.parametrize(
    "method,path,action,permissions",
    [
        ("POST", EXPORT + "/revocations", None, ["approve"]),
        ("GET", EXPORT, None, ["approve"]),
        ("POST", "/appeal/actions", "REJECT", ["approve"]),
        ("POST", "/appeal/actions", "REVOKE", ["appeal"]),
        ("POST", "/appeal/actions", "CORRECT", ["appeal"]),
        ("POST", "/appeal/actions", "RECONCILE", ["appeal"]),
        ("POST", "/appeal/reading", "CANCEL", ["appeal"]),
        ("POST", "/v2/returns/c/assist/withdraw", None, ["approve"]),
        ("POST", "/v1/evidence/e/holds", None, ["approve"]),
    ],
)
def test_h06_protection_keeps_authorized_containment(method, path, action, permissions):
    dispatch(method, path, action, permissions)
    with pytest.raises(Problem, match="ACCESS_DENIED"):
        dispatch(method, path, action, ["shipping"])


@pytest.mark.parametrize(
    "method,path,action,permissions",
    [
        ("GET", PHOTO, None, ["risk", "originals"]),
        ("GET", "/v1/downloads/id", None, ["originals"]),
        ("GET", "/appeal/preview", None, ["approve"]),
        ("GET", "/appeal/download/id", None, ["appeal"]),
        ("POST", EXPORT + "/grants", "REVOKE", ["approve"]),
        ("POST", "/v1/returns/c/view-grants", "REJECT", ["originals"]),
        ("POST", "/appeal/grant", "CORRECT", ["appeal"]),
        ("POST", "/appeal/actions", "BUILD", ["appeal"]),
        ("POST", "/appeal/actions", "REQUEST", ["appeal"]),
        ("POST", "/appeal/actions", "APPROVE", ["approve"]),
        ("POST", "/appeal/actions", "SUBMIT", ["appeal"]),
        ("POST", "/appeal/actions", None, ["appeal"]),
        ("POST", "/appeal/actions", ["REVOKE"], ["appeal"]),
        ("POST", "/appeal/reading", "START", ["appeal"]),
    ],
)
def test_h06_protection_denies_distribution_before_dispatch(method, path, action, permissions):
    with pytest.raises(Problem, match="RECONCILIATION_HOLD"):
        dispatch(method, path, action, permissions)
    dispatch(method, path, action, permissions, active=False)


@pytest.mark.parametrize("permissions", [["risk"], ["originals"]])
def test_h06_photo_requires_original_access_and_risk_first(permissions):
    with pytest.raises(Problem, match="ACCESS_DENIED"):
        dispatch("GET", PHOTO, None, permissions)

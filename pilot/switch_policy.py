"""Local rollout gates. Preserve history, in-progress recordings and containment operations."""

from core.common import now, require, utc

TARGETS = ("service", "ST-03", "RC-02")
SCOPES = TARGETS + ("assist", "exports")


def in_window(change, stamp):
    return change.get("at", "") <= stamp < change["expires_at"]


def draining(board):
    change = board.get("pending")
    return bool(change and in_window(change, utc(now())))


def isolated(board):
    return bool(board.get("isolated") or board.get("journal"))


def suspended(env, lane):
    repo = getattr(env, "repo", None)
    if not repo:
        return False
    board = repo.data.get("switching", {})
    return isolated(board) or draining(board) or lane in board.get("paused", ())


def enforce(repo, station, path, method, action):
    board = repo.data.get("switching", {})
    if not board:
        return
    if isolated(board):
        # Keep stop-loss operations and the ability to finish a recording.
        stop_loss = (
            (path.startswith("/edge/v1/sessions/") and path.endswith("/commands"))
            or path == "/lab/device"
            or (path.endswith("/holds") and action == "HOLD")
            or path.endswith(("/revocations", "/withdraw"))
            or (path == "/appeal/actions" and action in ("REVOKE", "REJECT", "RECONCILE", "CORRECT"))
        )
        require(
            (
                method == "GET"
                and not path.startswith(("/v1/downloads/", "/appeal/download/", "/appeal/preview"))
                and "/assist/photos/" not in path
            )
            or stop_loss,
            409,
            "SWITCH_ISOLATED",
        )
    if method != "POST":
        return
    scopes = board.get("paused", ())
    scan = path == "/v1/shifts" or path.startswith("/edge/v1/scans")
    intake = scan or path in ("/v1/orders/events", "/v1/returns")
    assist = path.startswith("/v2/returns/") and "/assist/" in path and path.endswith(("/photos", "/graph"))
    export = (
        path in ("/v1/exports", "/appeal/grant")
        or (path.startswith("/v1/exports/") and path.endswith("/grants"))
        or (path == "/appeal/actions" and action not in ("REVOKE", "REJECT", "RECONCILE", "CORRECT"))
    )
    if (
        (intake and ("service" in scopes or draining(board)))
        or (scan and station in scopes)
        or (assist and "assist" in scopes)
        or (export and "exports" in scopes)
    ):
        require(False, 409, "SWITCH_PAUSED")

"""Verify a signed offline capability. Reboot or time regression closes the gate."""

import base64
from copy import deepcopy
from datetime import datetime, timedelta

import rfc8785
from cryptography.exceptions import InvalidSignature

from core.common import validate


class Offline:
    def __init__(self, public, tenant, station, boot, config_hash, key_id="shift-1"):
        self.key = public
        self.tenant = tenant
        self.station = station
        self.boot = boot
        self.config_hash = config_hash
        self.key_id = key_id
        self.body = None
        self.revoked = False

    def install(self, packet, tick, *, authenticated_at=None):
        validate("issueShiftResult", packet)
        b = packet["body"]
        try:
            self.key.verify(base64.b64decode(packet["signature_b64"], validate=True), rfc8785.dumps(b))
        except InvalidSignature as e:
            raise ValueError("invalid signature") from e
        if (b["tenant_id"], b["station_id"], b["config_sha256"], b["key_id"]) != (
            self.tenant,
            self.station,
            self.config_hash,
            self.key_id,
        ):
            raise ValueError("ticket scope")
        # Only installed on a freshly authenticated online exchange. Local wall time is never trusted.
        start = datetime.fromisoformat(b["not_before"])
        end = datetime.fromisoformat(b["expires_at"])
        baseline = datetime.fromisoformat(packet["server_time"])
        if authenticated_at is not None:
            baseline = max(baseline, authenticated_at)
        if not start <= baseline < end:
            raise ValueError("ticket time")
        if self.body and self.body["shift_ticket_id"] == b["shift_ticket_id"]:
            return
        self.body = deepcopy(b)
        self.zero = tick
        self.origin = baseline
        self.until = end
        self.revoked = False

    def instant(self, tick):
        return self.origin + timedelta(milliseconds=tick - self.zero)

    def allowed(self, action, actor, boot, tick, *, active=False):
        if not self.body or self.body["actor_id"] != actor or boot != self.boot:
            return False
        if action not in self.body["allowed_actions"]:
            return False
        if active and action in {"SEAL", "ABORT"}:
            return True
        return not self.revoked and tick >= self.zero and self.instant(tick) < self.until

    def can_start(self, actor, boot, tick):
        return self.allowed("CAPTURE", actor, boot, tick)


def reconcile(c, gate, intervals, reply):
    validate("recheckShiftResult", reply)
    if gate.body is None or reply["shift_ticket_id"] != gate.body["shift_ticket_id"]:
        raise ValueError("wrong ticket")
    revoked = datetime.fromisoformat(reply["revoked_at"]) if reply["revoked_at"] else None
    gate.revoked = gate.revoked or reply["status"] != "VALID"
    result = {}
    for session, first, last in intervals:
        local = c.execute(
            "SELECT boot_id,ticket,state FROM local_session WHERE tenant=? AND session_id=? AND station=?",
            (gate.tenant, session, gate.station),
        ).fetchone()
        if not local or local[1] != reply["shift_ticket_id"]:
            raise ValueError("foreign session")
        bad = (
            local[2] == "QUARANTINED"
            or local[0] != gate.boot
            or first is None
            or last is None
            or first < gate.zero
            or last < first
            or gate.instant(last) >= gate.until
            or (revoked and gate.instant(last) >= revoked)
            or (reply["status"] == "REVOKED" and not revoked)
        )
        if bad:
            c.execute(
                """UPDATE local_session SET state='QUARANTINED',revision=revision+1
                       WHERE tenant=? AND session_id=? AND state IN ('ABORTED','SEALED')""",
                (gate.tenant, session),
            )
            c.execute(
                """UPDATE transfer SET frozen=1 WHERE tenant=? AND evidence_id IN
                       (SELECT evidence_id FROM local_session WHERE tenant=? AND session_id=?)""",
                (gate.tenant, gate.tenant, session),
            )
        result[session] = "REVIEW" if bad else "CLEAR"
    return result

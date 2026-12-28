"""Local H05 protocol. A disposable recipient sees only simulated identifiers and attachment hashes."""

import re
from copy import deepcopy
from datetime import datetime
from threading import Lock
from uuid import uuid4

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core.common import Problem, digest, now, require, utc

SCENARIOS = ("NORMAL", "WRONG_HASH", "WRONG_TARGET", "REVOKED", "WRONG_RECEIPT")
TARGET = "SIM-DESK"
CORRECTION = "RETRACT_PRIOR_VERSION"


def validate(payload):
    require(
        isinstance(payload, dict) and set(payload) == {"recipient", "snapshot", "files"},
        422,
        "RECEIPT_FIELDS",
    )
    require(payload["recipient"] == TARGET, 409, "WRONG_TARGET")
    require(
        isinstance(payload["snapshot"], str) and re.fullmatch(r"[A-Za-z0-9_-]{1,96}", payload["snapshot"]),
        422,
        "SNAPSHOT",
    )
    files = payload["files"]
    require(isinstance(files, list) and 0 < len(files) <= 62, 422, "FILE_COUNT")
    seen = set()
    for row in files:
        require(
            isinstance(row, dict)
            and set(row) == {"name", "sha256"}
            and isinstance(row["name"], str)
            and re.fullmatch(r"(report\.pdf|checks/summary\.json|media/[0-9]{3}\.png)", row["name"])
            and row["name"] not in seen
            and isinstance(row["sha256"], str)
            and re.fullmatch(r"[a-f0-9]{64}", row["sha256"]),
            422,
            "ATTACHMENT",
        )
        seen.add(row["name"])


def verify_ack(public, packet, expected, key, prior=None):
    """Pin the configured public key. A valid signature for another operation still fails."""
    require(isinstance(packet, dict) and set(packet) == {"ack", "signature"}, 409, "WRONG_RECEIPT")
    body = packet["ack"]
    require(isinstance(body, dict) and isinstance(packet["signature"], str), 409, "WRONG_RECEIPT")
    try:
        public.verify(bytes.fromhex(packet["signature"]), rfc8785.dumps(body))
        instant = datetime.fromisoformat(body["received_at"])
    except (InvalidSignature, ValueError, KeyError, TypeError) as exc:
        raise Problem(409, "WRONG_RECEIPT") from exc
    validate(expected)
    reference = body.get("reference")
    prefix = "ACK-" if prior else "SIM-"
    require(
        instant.tzinfo is not None
        and isinstance(reference, str)
        and re.fullmatch(prefix + r"[0-9a-f]{32}", reference)
        and body
        == dict(
            recipient=expected["recipient"],
            snapshot=expected["snapshot"],
            approval_digest=digest(expected),
            key=key,
            correction_of=prior,
            operation=CORRECTION if prior else "REGISTER",
            received_at=body["received_at"],
            reference=reference,
            simulation=True,
        ),
        409,
        "WRONG_RECEIPT",
    )
    return reference


class Receiver:
    """One simulated approval per receiver. Only a withdrawal notice may follow revocation."""

    def __init__(self, expected):
        validate(expected)
        self._approval = digest(expected)
        self._snapshot = expected["snapshot"]
        self._key = Ed25519PrivateKey.generate()
        self._lock = Lock()
        self._revoked = False
        self._registered = None
        self._correction = None

    @property
    def public(self):
        return self._key.public_key()

    def _ack(self, key, previous):
        body = dict(
            recipient=TARGET,
            snapshot=self._snapshot,
            approval_digest=self._approval,
            key=key,
            correction_of=previous,
            operation=CORRECTION if previous else "REGISTER",
            reference=("ACK-" if previous else "SIM-") + uuid4().hex,
            received_at=utc(now()),
            simulation=True,
        )
        return dict(ack=body, signature=self._key.sign(rfc8785.dumps(body)).hex())

    def register(self, payload, key):
        with self._lock:
            # Never serve a cached receipt to a request made after withdrawal.
            require(not self._revoked, 409, "REVOKED")
            require(
                isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", key), 422, "SUBMISSION_KEY"
            )
            validate(payload)
            require(payload["snapshot"] == self._snapshot, 409, "STALE_SNAPSHOT")
            require(digest(payload) == self._approval, 409, "WRONG_HASH")
            if self._registered:
                require(self._registered["ack"]["key"] == key, 409, "ALREADY_REGISTERED")
            else:
                self._registered = self._ack(key, None)
            return deepcopy(self._registered)

    def revoke(self):
        with self._lock:
            self._revoked = True

    def retract(self, previous, key):
        with self._lock:
            require(self._revoked, 409, "ACTIVE_APPROVAL")
            if self._registered is None or self._registered["ack"]["reference"] != previous:
                raise Problem(409, "NO_MATCH")
            require(
                isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", key), 422, "SUBMISSION_KEY"
            )
            require(key != self._registered["ack"]["key"], 409, "KEY_REUSE")
            if self._correction:
                require(self._correction["ack"]["key"] == key, 409, "ALREADY_CORRECTED")
            else:
                self._correction = self._ack(key, previous)
            return deepcopy(self._correction)

    def audit(self):
        with self._lock:
            return dict(
                revoked=self._revoked,
                receipt_count=int(self._registered is not None),
                correction_count=int(self._correction is not None),
            )


def exercise(expected: dict, scenario: str) -> dict:
    require(scenario in SCENARIOS, 422, "BAD_SCENARIO")
    receiver = Receiver(expected)
    public = receiver.public
    submitted = deepcopy(expected)
    key = uuid4().hex
    correction_key = uuid4().hex
    if scenario == "WRONG_HASH":
        first = submitted["files"][0]
        first["sha256"] = ("f" if first["sha256"][0] != "f" else "0") + first["sha256"][1:]
    if scenario == "WRONG_TARGET":
        submitted["recipient"] = "OTHER"
    if scenario == "REVOKED":
        receiver.revoke()
    result = dict(
        received_digest=digest(submitted),
        approval_digest=digest(expected),
        reference=None,
        correction=None,
        correction_of=None,
        received_at=None,
        corrected_at=None,
        recipient=submitted["recipient"],
        replay_same=False,
        replay_blocked=False,
        receipt_verified=False,
        reason=None,
        simulated=True,
    )
    try:
        packet = receiver.register(submitted, key)
        result["replay_same"] = packet == receiver.register(submitted, key)
        require(result["replay_same"], 409, "REPLAY_CHANGED")
        if scenario == "WRONG_RECEIPT":
            # Return transit corruption. The receiver's own record remains intact.
            packet["ack"]["approval_digest"] = "0" * 64
        previous = verify_ack(public, packet, expected, key)
        result.update(reference=previous, received_at=packet["ack"]["received_at"], receipt_verified=True)
        receiver.revoke()
        notice = receiver.retract(previous, correction_key)
        require(notice == receiver.retract(previous, correction_key), 409, "CORRECTION_CHANGED")
        reference = verify_ack(public, notice, expected, correction_key, previous)
        result.update(
            correction=reference,
            correction_of=notice["ack"]["correction_of"],
            corrected_at=notice["ack"]["received_at"],
        )
    except Problem as exc:
        result["reason"] = exc.code
    finally:
        receiver.revoke()
    try:
        receiver.register(expected, key)
    except Problem as exc:
        result["replay_blocked"] = exc.code == "REVOKED"
    result.update(receiver.audit())
    passed = bool(
        result["reason"] is None
        and result["receipt_verified"]
        and result["correction"]
        and result["replay_blocked"]
        and result["receipt_count"] == result["correction_count"] == 1
    )
    return dict(result, passed=passed, needs_reconciliation=bool(result["receipt_count"] and not passed))

import hashlib
from dataclasses import dataclass

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from core.common import Problem, require
from core.uow import Context


@dataclass(frozen=True)
class Identity:
    key: Ed25519PublicKey
    issuer: str
    audience: str

    def verify(self, request, rid, device_only=False):
        # The TLS terminator populates the verified ASGI TLS extension. Never trust forwarded identity headers.
        tls = request.scope.get("extensions", {}).get("tls", {})
        require(not tls.get("client_cert_error"), 403, "INVALID_CERTIFICATE")
        chain = tls.get("client_cert_chain", [])
        cert = None
        if chain:
            from cryptography import x509
            from cryptography.hazmat.primitives import serialization

            raw = chain[0].encode() if isinstance(chain[0], str) else chain[0]
            der = (
                x509.load_pem_x509_certificate(raw).public_bytes(serialization.Encoding.DER)
                if raw.startswith(b"-----")
                else raw
            )
            cert = hashlib.sha256(der).hexdigest()
        if device_only and cert:
            return Context("", "device", rid, cert)
        header = request.headers.get("authorization", "")
        require(header.startswith("Bearer "), 401, "LOGIN_REQUIRED")
        try:
            data = jwt.decode(
                header[7:],
                self.key,
                algorithms=["EdDSA"],
                audience=self.audience,
                issuer=self.issuer,
                options={"require": ["exp", "iss", "aud", "sub", "tenant", "iat", "nbf"]},
            )
            for f in ("tenant", "sub"):
                require(isinstance(data[f], str) and 0 < len(data[f].strip()) <= 120, 401, "BAD_IDENTITY")
        except jwt.InvalidTokenError as e:
            raise Problem(401, "BAD_IDENTITY") from e
        return Context(data["tenant"], data["sub"], rid, cert, expires=int(data["exp"]))


def scopes(c, ctx, roles):
    rows = c.execute(
        """select * from role_scope where tenant_id=%s and actor_id=%s and role_code=any(%s)
                 and revoked_at is null and expires_at>clock_timestamp()""",
        (ctx.tenant, ctx.actor, list(roles)),
    ).fetchall()
    require(rows, 403, "NO_SCOPE")
    return rows


def station_auth(c, ctx, body):
    require(ctx.cert, 403, "DEVICE_REQUIRED")
    station = c.execute("select * from station where cert_ref=%s and enabled", (ctx.cert,)).fetchone()
    require(
        station and station["station_id"] == body.get("station_id", station["station_id"]),
        403,
        "DEVICE_MISMATCH",
    )
    rights = [
        r
        for r in scopes(c, ctx, ["PACKER", "RECEIVER"])
        if r["warehouse_id"] == station["warehouse_id"] and r["role_code"] == station["required_role"]
    ]
    require(rights, 403, "WAREHOUSE_DENIED")
    if "config_sha256" in body:
        require(station["config_sha256"] == body["config_sha256"], 409, "CONFIG_CHANGED")
    return station, max(x["expires_at"] for x in rights)

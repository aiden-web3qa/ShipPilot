"""Local RFC 3161 profile. Trust is pinned to this disposable lab, never to the response."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from secrets import randbits
from typing import Protocol

from asn1crypto import cms, tsp
from asn1crypto import x509 as dercert
from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from core.common import Problem, now, require, utc

POLICY = "1.3.6.1.4.1.32473.17.1"
ALG = {"algorithm": "sha256"}
DER = serialization.Encoding.DER
PEM = serialization.Encoding.PEM


class TimeProofProvider(Protocol):
    def issue(self, request: bytes) -> bytes: ...
    def verify(
        self, request: bytes, response: bytes, expected_digest: str, received_at: datetime
    ) -> dict: ...
    def status(self) -> dict: ...


def check(ok, code):
    require(ok, 409, code)


def query(digest: str) -> bytes:
    require(
        isinstance(digest, str) and len(digest) == 64 and all(c in "0123456789abcdef" for c in digest),
        422,
        "DIGEST",
    )
    return tsp.TimeStampReq(
        {
            "version": "v1",
            "message_imprint": {"hash_algorithm": ALG, "hashed_message": bytes.fromhex(digest)},
            "req_policy": POLICY,
            "nonce": randbits(127) | (1 << 127),
            "cert_req": True,
        }
    ).dump()


def parse(raw: bytes):
    q = tsp.TimeStampReq.load(raw, strict=True)
    check(
        q["version"].native == "v1" and q["cert_req"].native and q["extensions"].native is None, "BAD_TSQ"
    )
    check(q["req_policy"].native == POLICY, "TSA_POLICY")
    check(type(q["nonce"].native) is int and q["nonce"].native > 0, "TSA_NONCE")
    imprint = q["message_imprint"]
    check(
        imprint["hash_algorithm"]["algorithm"].native == "sha256"
        and len(imprint["hashed_message"].native) == 32,
        "TSA_ALGORITHM",
    )
    return q


def certificate(name, subject_key, signer, at, issuer=None):
    ca = issuer is None
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer.subject if issuer else subject)
        .public_key(subject_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(at - timedelta(days=2))
        .not_valid_after(at + timedelta(days=35 if ca else 25))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=0 if ca else None), critical=True)
        .add_extension(
            x509.KeyUsage(not ca, False, False, False, False, ca, ca, False, False), critical=True
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(subject_key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()), critical=False
        )
    )
    if not ca:
        builder = builder.add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.TIME_STAMPING]), critical=True
        )
    return builder.sign(signer, hashes.SHA256())


class Verifier:
    def __init__(self, root, signer, crl):
        self.root = root
        self.signer = signer
        self.crl = crl

    def status(self) -> dict:
        return dict(
            simulated=True,
            issuer="Ship Simulation Timestamp",
            policy=POLICY,
            type="SIMULATED_RFC3161",
            root_sha256=self.root.fingerprint(hashes.SHA256()).hex(),
            cert_sha256=self.signer.fingerprint(hashes.SHA256()).hex(),
            crl_next=utc(self.crl.next_update_utc),
        )

    def verify(self, request: bytes, response: bytes, expected_digest: str, received_at: datetime) -> dict:
        try:
            return self._verify(request, response, expected_digest, received_at)
        except InvalidSignature as exc:
            raise Problem(409, "TSA_SIGNATURE") from exc
        except (
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            AttributeError,
            OverflowError,
            UnsupportedAlgorithm,
            x509.ExtensionNotFound,
        ) as exc:
            raise Problem(409, "TSA_MALFORMED") from exc

    def _verify(self, request, response, expected_digest, received_at, *, archived_at=None):
        at = now() if archived_at is None else archived_at
        check(at <= now(), "TSA_CLOCK")
        q = parse(request)
        check(bool(response), "TSA_PENDING")
        check(q["message_imprint"]["hashed_message"].native.hex() == expected_digest, "TSA_DIGEST")
        msg = tsp.TimeStampResp.load(response, strict=True)
        check(msg["status"]["status"].native in ("granted", "granted_with_mods"), "TSA_REJECTED")
        token = msg["time_stamp_token"]
        check(token["content_type"].native == "signed_data", "TSA_TOKEN")
        signed = token["content"]
        check(
            signed["version"].native == "v3"
            and len(signed["signer_infos"]) == 1
            and len(signed["certificates"]) == 1,
            "TSA_CHAIN",
        )
        enc = signed["encap_content_info"]
        check(enc["content_type"].native == "tst_info", "TSA_CONTENT")
        info = enc["content"].parsed
        check(info["version"].native == "v1" and info["policy"].native == POLICY, "TSA_POLICY")
        check(info["nonce"].native == q["nonce"].native, "TSA_NONCE")
        imprint = info["message_imprint"]
        check(imprint["hash_algorithm"]["algorithm"].native == "sha256", "TSA_ALGORITHM")
        check(imprint["hashed_message"].native.hex() == expected_digest, "TSA_DIGEST")
        issued = info["gen_time"].native
        check(received_at <= issued <= at and info["serial_number"].native > 0, "TSA_CLOCK")
        signer = signed["signer_infos"][0]
        check(
            len(signed["digest_algorithms"]) == 1
            and signed["digest_algorithms"][0]["algorithm"].native == "sha256"
            and signer["digest_algorithm"]["algorithm"].native == "sha256"
            and signer["signature_algorithm"]["algorithm"].native == "rsassa_pkcs1v15",
            "TSA_ALGORITHM",
        )
        cert_der = signed["certificates"][0].chosen.dump()
        check(cert_der == self.signer.public_bytes(DER), "TSA_ISSUER")
        cert = x509.load_der_x509_certificate(cert_der)
        root = self.root
        root.verify_directly_issued_by(root)
        cert.verify_directly_issued_by(root)
        check(
            root.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
            and not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca,
            "TSA_CHAIN",
        )
        check(
            root.extensions.get_extension_for_class(x509.KeyUsage).value.key_cert_sign
            and cert.extensions.get_extension_for_class(x509.KeyUsage).value.digital_signature,
            "TSA_KEY_USAGE",
        )
        check(
            all(x.not_valid_before_utc <= issued <= x.not_valid_after_utc for x in [cert, root]),
            "TSA_EXPIRED",
        )
        eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage)
        check(eku.critical and list(eku.value) == [ExtendedKeyUsageOID.TIME_STAMPING], "TSA_EKU")
        root_public = root.public_key()
        check(
            isinstance(root_public, rsa.RSAPublicKey)
            and self.crl.issuer == root.subject
            and self.crl.is_signature_valid(root_public),
            "TSA_CRL",
        )
        check(
            self.crl.last_update_utc <= at < self.crl.next_update_utc
            and self.crl.get_revoked_certificate_by_serial_number(cert.serial_number) is None,
            "TSA_REVOKED_OR_UNKNOWN",
        )
        sid = signer["sid"]
        check(
            sid.name == "issuer_and_serial_number"
            and sid.chosen["serial_number"].native == cert.serial_number
            and sid.chosen["issuer"].dump() == cert.issuer.public_bytes(),
            "TSA_ISSUER",
        )
        attrs = signer["signed_attrs"]
        check(len(attrs) == 3 and all(len(x["values"]) == 1 for x in attrs), "TSA_ATTRS")
        values = {x["type"].native: x["values"][0] for x in attrs}
        check(
            values["content_type"].native == "tst_info"
            and values["message_digest"].native == sha256(enc["content"].contents).digest(),
            "TSA_CONTENT",
        )
        identifiers = values["signing_certificate_v2"]["certs"]
        check(
            len(identifiers) == 1
            and identifiers[0]["hash_algorithm"]["algorithm"].native == "sha256"
            and identifiers[0]["cert_hash"].native == sha256(cert_der).digest(),
            "TSA_CERT_HASH",
        )
        key = cert.public_key()
        if not isinstance(key, rsa.RSAPublicKey):
            raise Problem(409, "TSA_KEY_USAGE")
        key.verify(signer["signature"].native, attrs.untag().dump(), padding.PKCS1v15(), hashes.SHA256())
        return {
            **self.status(),
            "verified_at": utc(at),
            "issued_at": utc(issued),
            "serial": str(info["serial_number"].native),
            "request_sha256": sha256(request).hexdigest(),
            "response_sha256": sha256(response).hexdigest(),
            "manifest_sha256": expected_digest,
            "algorithm": "sha256",
            "verified": True,
            "third_party": False,
        }


class Simulation(Verifier):
    """No external calls. Only the DER query can cross the issuance boundary."""

    def __init__(self, *, revoked=False):
        at = now()
        root_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.root = certificate("Ship Simulation Root", root_key, root_key, at)
        self.signer = certificate("Ship Simulation Timestamp", self.key, root_key, at, self.root)
        builder = (
            x509.CertificateRevocationListBuilder()
            .issuer_name(self.root.subject)
            .last_update(at - timedelta(days=1))
            .next_update(at + timedelta(days=7))
            .add_extension(x509.CRLNumber(1), critical=False)
        )

        if revoked:
            record = (
                x509.RevokedCertificateBuilder()
                .serial_number(self.signer.serial_number)
                .revocation_date(at - timedelta(minutes=1))
                .build()
            )
            builder = builder.add_revoked_certificate(record)
        self.crl = builder.sign(root_key, hashes.SHA256())

    def issue(self, request: bytes) -> bytes:
        q = parse(request)
        cert = dercert.Certificate.load(self.signer.public_bytes(DER))
        info = tsp.TSTInfo(
            {
                "version": "v1",
                "policy": POLICY,
                "message_imprint": q["message_imprint"],
                "serial_number": x509.random_serial_number(),
                "gen_time": datetime.now(UTC),
                "nonce": q["nonce"].native,
            }
        )
        attrs = cms.CMSAttributes(
            [
                {"type": "content_type", "values": ["tst_info"]},
                {"type": "message_digest", "values": [sha256(info.dump()).digest()]},
                {
                    "type": "signing_certificate_v2",
                    "values": [{"certs": [{"cert_hash": sha256(cert.dump()).digest()}]}],
                },
            ]
        )
        signer = {
            "version": "v1",
            "sid": {
                "issuer_and_serial_number": {"issuer": cert.issuer, "serial_number": cert.serial_number}
            },
            "digest_algorithm": ALG,
            "signed_attrs": attrs,
            "signature_algorithm": {"algorithm": "rsassa_pkcs1v15"},
            "signature": self.key.sign(attrs.dump(), padding.PKCS1v15(), hashes.SHA256()),
        }
        signed = {
            "version": "v3",
            "digest_algorithms": [ALG],
            "encap_content_info": {"content_type": "tst_info", "content": info},
            "certificates": [cert],
            "signer_infos": [signer],
        }
        response = tsp.TimeStampResp(
            {
                "status": {"status": "granted"},
                "time_stamp_token": {"content_type": "signed_data", "content": signed},
            }
        )
        return response.dump()

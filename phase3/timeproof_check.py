"""Validate a simulation bundle offline, using independently recorded pins."""

import argparse
import json
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from cryptography import x509

from core.common import Problem, decode, require
from phase3.timeproof_tsa import PEM, Verifier

MEMBERS = {
    "root.pem",
    "root.der",
    "signer.der",
    "simulation.crl",
    "request.tsq",
    "response.tsr",
    "verification.json",
}


def check_bundle(path, root_sha256, manifest_sha256, received_at):
    require(received_at.tzinfo is not None, 422, "TIMEZONE_REQUIRED")
    with ZipFile(path) as z:
        require(len(z.namelist()) == len(MEMBERS) and set(z.namelist()) == MEMBERS, 422, "BUNDLE_CONTENT")
        require(sum(m.file_size for m in z.infolist()) < 1_048_576, 422, "BUNDLE_LIMIT")
        root_der = z.read("root.der")
        require(sha256(root_der).hexdigest() == root_sha256, 409, "ROOT_CHANGED")
        root = x509.load_der_x509_certificate(root_der)
        require(root.public_bytes(PEM) == z.read("root.pem"), 409, "ROOT_CHANGED")
        verifier = Verifier(
            root,
            x509.load_der_x509_certificate(z.read("signer.der")),
            x509.load_der_x509_crl(z.read("simulation.crl")),
        )
        proof = verifier.verify(z.read("request.tsq"), z.read("response.tsr"), manifest_sha256, received_at)
        data = decode(z.read("verification.json"))
        require(
            datetime.fromisoformat(data["source"]["received_at"]) == received_at
            and data["source"]["manifest_sha256"] == manifest_sha256,
            409,
            "SOURCE_CHANGED",
        )
        for key in ("verification", "original_verification"):
            require(
                all(data[key].get(k) == v for k, v in proof.items() if k != "verified_at"),
                409,
                "PROOF_CHANGED",
            )
        return proof


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--root-sha256", required=True)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--received-at", required=True, type=datetime.fromisoformat)
    args = parser.parse_args()
    try:
        print(
            json.dumps(
                check_bundle(args.bundle, args.root_sha256, args.manifest_sha256, args.received_at),
                indent=2,
            )
        )
    except (
        Problem,
        OSError,
        ValueError,
        BadZipFile,
        KeyError,
        AttributeError,
        TypeError,
        RuntimeError,
    ) as exc:
        parser.exit(
            1,
            "Simulation proof not verified: "
            + (exc.code if isinstance(exc, Problem) else type(exc).__name__)
            + "\n",
        )


if __name__ == "__main__":
    main()

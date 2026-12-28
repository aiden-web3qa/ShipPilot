import json
from base64 import b64decode

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from core.common import Problem, digest, require, validate
from edge.manifest import canonical


def verify(packet, manifest, tenant, objects, keys):
    canonical(manifest)
    validate("Receipt", packet)
    body = packet["body"]
    key = keys.get(body["key_id"])
    require(key and body["algorithm"] == "Ed25519", 409, "UNTRUSTED_KEY")
    try:
        key.verify(b64decode(packet["signature_b64"], validate=True), rfc8785.dumps(body))
    except (ValueError, InvalidSignature) as exc:
        raise Problem(409, "INVALID_SIGNATURE") from exc
    require(
        body["tenant_id"] == tenant
        and body["evidence_id"] == manifest["evidence_id"]
        and body["manifest_version"] == manifest["manifest_version"]
        and body["manifest_sha256"] == digest(manifest),
        409,
        "RECEIPT_TARGET",
    )
    require(body["objects"] == objects and len(objects) == len(manifest["assets"]), 409, "OBJECT_VERSION")
    for a, o in zip(manifest["assets"], objects, strict=True):
        require(
            all(a[k] == o[k] for k in ("asset_id", "bytes", "sha256"))
            and o["version_id"]
            and o["object_ref"],
            409,
            "RECEIPT_ASSET",
        )
    return True


def main():
    import argparse
    from pathlib import Path

    args = argparse.ArgumentParser()
    args.add_argument("folder", type=Path)
    args.add_argument("--keys", type=Path, required=True)
    args.add_argument("--tenant", required=True)
    opt = args.parse_args()
    keys = {
        k: Ed25519PublicKey.from_public_bytes(b64decode(v, validate=True))
        for k, v in json.loads(opt.keys.read_bytes()).items()
    }

    def load(name):
        from core.common import decode

        return decode((opt.folder / name).read_bytes())

    verify(load("receipt.json"), load("manifest.json"), opt.tenant, load("objects.json"), keys)
    print("PASS receipt", load("receipt.json")["body"]["receipt_id"])


if __name__ == "__main__":
    main()

"""The fixture transport is never registered on production endpoints."""

import base64
import hashlib
import json
from copy import deepcopy
from pathlib import Path

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

FIX = Path(__file__).resolve().parents[1] / "tests/fixtures"


def read(prefix):
    return json.loads(next(FIX.glob(prefix + "-*.json")).read_text("utf8"))


def verify(steps, key=None):
    trusted = read("08")
    pub = Ed25519PublicKey.from_public_bytes(
        key if key is not None else base64.b64decode(trusted["public_key_b64"])
    )
    for step, register in ((7, 2), (14, 9)):
        receipt = steps[step - 1]["response"]["receipt"]
        body = receipt["body"]
        manifest = steps[register - 1]["body"]["manifest"]
        try:
            pub.verify(base64.b64decode(receipt["signature_b64"], validate=True), rfc8785.dumps(body))
            digest = hashlib.sha256(rfc8785.dumps(manifest)).hexdigest()
            if (
                body["key_id"] != trusted["key_id"]
                or body["manifest_sha256"] != digest
                or body["evidence_id"] != manifest["evidence_id"]
            ):
                raise ValueError("wrong object")
        except (InvalidSignature, ValueError) as exc:
            raise ValueError(f"第 {step} 步收件凭证无效") from exc


class Tape:
    def __init__(self):
        self.steps = read("02")["exchanges"]
        verify(self.steps)
        self.index = 0

    def take(self, method, path, body, headers):
        if self.index >= len(self.steps):
            raise ValueError("end of tape")
        x = self.steps[self.index]
        if (x["method"], x["path"], x.get("body")) != (method, path, body) or any(
            headers.get(k) != v for k, v in x["headers"].items()
        ):
            raise ValueError(f"第 {self.index + 1} 步请求不匹配")
        self.index += 1
        return deepcopy(x["response"])

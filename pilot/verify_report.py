"""Verify the local rehearsal export with a separately recorded public-key fingerprint."""

import argparse
from hashlib import sha256
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from core.common import Problem, decode, digest, now, require, utc


def envelope(key, st, events, view):
    doc = dict(
        format="pilot-rehearsal/1",
        simulated=True,
        production_open=False,
        field_signed=False,
        at=utc(now()),
        state=st,
        events=events,
        reading=view["reading"],
        effective_mode=view["mode"],
        remaining_s=view["remaining_s"],
        scope=view["scope"],
        blockers=view["blockers"],
    )
    return sign(key, doc)


def sign(key, doc):
    pub = key.public_key().public_bytes_raw()
    h = digest(doc)
    return dict(
        report=doc,
        sha256=h,
        signature=key.sign(bytes.fromhex(h)).hex(),
        public_key=pub.hex(),
        fingerprint=sha256(pub).hexdigest(),
    )


def verify(data, pin):
    doc = data["report"]
    pub = bytes.fromhex(data["public_key"])
    require(sha256(pub).hexdigest() == pin == data["fingerprint"], 409, "UNTRUSTED_KEY")
    h = digest(doc)
    require(h == data["sha256"], 409, "DIGEST")
    Ed25519PublicKey.from_public_bytes(pub).verify(bytes.fromhex(data["signature"]), bytes.fromhex(h))
    if doc.get("format") == "fault/1":
        from pilot.fault_model import validate_report as validate_fault

        validate_fault(doc)
        return h
    if doc.get("format") == "trial/1":
        from pilot.trial_model import validate_report

        validate_report(doc)
        return h
    if doc.get("format") == "switch/1":
        from pilot.switchboard import validate as validate_switch

        validate_switch(data)
        return h
    if doc.get("format") == "continuity/1":
        from pilot.continuity import validate as validate_rehearsal

        validate_rehearsal(data)
        return h
    st = doc["state"]
    if doc["format"] == "appeal-rehearsal/1":
        from pilot.appeal import validate_export

        require(doc["sender"] == pin, 409, "UNTRUSTED_KEY")
        validate_export(doc)
        return h
    if doc["format"] == "endurance-rehearsal/1":
        from pilot.endurance import validate_export

        validate_export(doc)
        return h
    if doc["format"] == "equipment-rehearsal/1":
        from pilot.rig import validate_export

        validate_export(doc)
        return h
    if doc["format"] == "shift-rehearsal/1":
        from pilot.watch import validate

        require(
            all(
                item["simulated"] is True
                and item["production_open"] is False
                and item["field_signed"] is False
                for item in (st, doc)
            ),
            409,
            "SCOPE",
        )
        validate(st, doc["events"])
        for event in doc["events"]:
            if event["action"] == "CHECK":
                info = event["info"]
                require(info["sha256"] == digest(info["result"]), 409, "CHECK")
        return h
    require(
        doc["format"] == "pilot-rehearsal/1"
        and all(
            item["simulated"] is True and item["production_open"] is False and item["field_signed"] is False
            for item in (st, doc)
        ),
        409,
        "SCOPE",
    )
    link = None
    for i, event in enumerate(doc["events"], 1):
        require(
            event["station"] == st["station"] and event["previous"] == link and event["revision"] == i,
            409,
            "CHAIN",
        )
        link = digest(event)
    require(
        len(doc["events"]) == st["revision"]
        and (doc["events"][-1]["state"] == digest(st) if link else st["mode"] == "TRAINING"),
        409,
        "STATE",
    )
    for check in st["checks"].values():
        require(check["sha256"] == digest(st["results"][check["group"]]), 409, "CHECK")
    return h


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("file", type=Path)
    parser.add_argument("--key", required=True)
    args = parser.parse_args()
    try:
        print("PASS local simulation", verify(decode(args.file.read_bytes()), args.key))
    except (
        ValueError,
        TypeError,
        AttributeError,
        IndexError,
        KeyError,
        InvalidSignature,
        Problem,
        OSError,
    ) as e:
        raise SystemExit("FAIL " + type(e).__name__) from e


if __name__ == "__main__":
    main()

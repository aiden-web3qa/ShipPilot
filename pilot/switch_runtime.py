"""Pinned local H07 application components. Signed instructions cannot execute arbitrary code.

The station program projects only the operator's already-authorized local rows. The
service aggregates that projection, never the database. Both applications can
negotiate wire 1, even when the other target has moved forward or rolled back.
"""

import json
import shutil
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import psycopg
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from core.common import Problem, decode, require
from edge.manifest import canonical
from edge.verify import verify
from phase3.timeproof_legacy import _format10, project
from pilot import persist_edge, persist_pg_schema

ROOT = Path(__file__).resolve().parent / "releases"
PUBLIC = bytes.fromhex("ae381f4cc673a4647b48da68deca019ec923a96f237fb06cfff36ffad47ecaa2")
SIGNER = sha256(PUBLIC).hexdigest()
STATIONS = ("ST-03", "RC-02")
TARGETS = ("service", *STATIONS)
VERSIONS = ("v1", "v2")
MANIFESTS = ("1.0", "1.1")
# Fixed opcodes. There are no path, SQL, code or URL operands in a package.
OPS = {
    "edge": ("read-queue", "inspect-parts"),
    "service": ("allow-visible-rows", "summarize-receipts"),
}


def defaults():
    return dict.fromkeys(TARGETS, "v1")


def _guard(value, reason):
    require(value, 409, "SWITCH_" + reason)


def _read(name):
    path = ROOT / name
    _guard(
        not ROOT.is_symlink()
        and not ROOT.is_junction()
        and not path.is_symlink()
        and not path.is_junction()
        and path.is_file()
        and path.stat().st_size <= 8192,
        "PACKAGE",
    )
    with path.open("rb") as fh:
        data = fh.read(8193)
    _guard(0 < len(data) <= 8192, "PACKAGE")
    return data


def _load(component, version):
    _guard(component in ("service", "edge") and version in VERSIONS, "VERSION")
    base = component + "-" + version
    try:
        data = _read(base + ".json")
        seal = decode(_read(base + ".seal"))
        checksum = sha256(data).digest()
        _guard(
            isinstance(seal, dict)
            and set(seal) == {"sha256", "signature"}
            and checksum.hex() == seal["sha256"],
            "PACKAGE",
        )
        Ed25519PublicKey.from_public_bytes(PUBLIC).verify(bytes.fromhex(seal["signature"]), checksum)
        body = decode(data)
        _guard(
            body["component"] == component
            and body["version"] == version
            and body["format"] == "ship-pilot/component/1",
            "PACKAGE",
        )
        _guard(
            body["wire"] == ([1, 2] if version == "v2" else [1])
            and body["programs"] == {str(n): list(OPS[component][:n]) for n in body["wire"]},
            "PACKAGE",
        )
        return body | dict(sha256=checksum.hex(), signer=SIGNER, ok=True)
    except (InvalidSignature, ValueError, TypeError, KeyError, OSError, Problem) as exc:
        raise Problem(409, "SWITCH_PACKAGE") from exc


def _info(descriptor):
    return {k: v for k, v in descriptor.items() if k not in ("programs", "format")}


def catalog():
    results = []
    for component in ("service", "edge"):
        for version in VERSIONS:
            try:
                results.append(_info(_load(component, version)))
            except Problem as exc:
                results.append(
                    dict(
                        component=component,
                        version=version,
                        ok=False,
                        error=exc.code,
                        sha256="",
                        signer=SIGNER,
                        manifests=[],
                        pg=[],
                        queue=[],
                        wire=[],
                        peers=[],
                        min_disk_bytes=0,
                    )
                )
    return results


def _validate(versions):
    _guard(
        isinstance(versions, dict)
        and set(versions) == set(TARGETS)
        and all(v in VERSIONS for v in versions.values()),
        "VERSION",
    )


def _pair(service, edge):
    _guard(service["version"] in edge["peers"] and edge["version"] in service["peers"], "INCOMPATIBLE")
    wire = set(service["wire"]).intersection(edge["wire"])
    _guard(wire and wire <= {1, 2}, "INCOMPATIBLE")
    return max(wire)


def _components(versions, stations=STATIONS):
    _validate(versions)
    components = {"service": _load("service", versions["service"])}
    for station in stations:
        edge = _load("edge", versions[station])
        _pair(components["service"], edge)
        components[station] = edge
    return components


def identity(versions):
    """Check only in-use artifacts between full readiness probes."""
    from core.common import digest

    return digest({key: value["sha256"] for key, value in _components(versions).items()})


def _row(row):
    # Reuse signed receipt verification by the archive handler. Do not infer
    # authenticity merely from transfer.status or the presence of a receipt.
    parts = row["parts"]
    pending = row["state"] == "SEALED" and not row["verified"]
    status = "VERIFIED" if row["verified"] else "PENDING" if pending else row["state"]
    return dict(
        row, inspection=dict(parts=len(parts), bytes=sum(part["size"] for part in parts), status=status)
    )


def _run(programs, station, payload):
    sites = (station,) if station else STATIONS
    service = programs["service"]
    wire = min(_pair(service, programs[site]) for site in sites)
    rows = payload["rows"]
    _guard(all(row["station"] in sites for row in rows), "STATION")
    for site in sites:
        for op in programs[site]["programs"][str(wire)]:
            if op == "read-queue":
                _guard(all(r["state"] in ("ABORTED", "QUARANTINED", "SEALED") for r in rows), "QUEUE")
            elif op == "inspect-parts":
                rows = [_row(row) if row["station"] == site else row for row in rows]
            else:
                raise Problem(409, "SWITCH_PACKAGE")
    for op in service["programs"][str(wire)]:
        if op == "allow-visible-rows":
            _guard(all(r["station"] in sites for r in rows), "STATION")
        elif op == "summarize-receipts":
            summary = dict(
                rows=len(rows),
                verified=sum(r["inspection"]["status"] == "VERIFIED" for r in rows),
                pending=sum(r["inspection"]["status"] == "PENDING" for r in rows),
                frozen=sum(bool(r["frozen"]) for r in rows),
                bytes=sum(r["inspection"]["bytes"] for r in rows),
            )
            return dict(payload, rows=rows, summary=summary)
        else:
            raise Problem(409, "SWITCH_PACKAGE")
    return payload


def archive(versions, station, payload):
    """Called after actor and station checks. Never read another operator's rows."""
    _guard(station is None or station in STATIONS, "STATION")
    return _run(_components(versions, (station,) if station else STATIONS), station, payload)


def check_transfer(versions, station, m, *, raw=None, checksum=None, evidence_id=None):
    """Read a sealed descriptor without changing transfer state or re-signing it.

    Returning successfully permits the *existing* sync flow to run its own
    independent receipt checks. It never marks a queue item complete.
    """
    _guard(station in STATIONS, "STATION")
    programs = _components(versions, (station,))
    try:
        version = m["schema_version"]
        _guard(
            version in MANIFESTS and all(version in body["manifests"] for body in programs.values()),
            "MANIFEST",
        )
        _guard(
            m["station_id"] == station and (evidence_id is None or m["evidence_id"] == evidence_id),
            "MANIFEST",
        )
        # The original v1 transport owns live 1.1 validation. For a v2 reader
        # or a legacy projection, validate before attempting custody or upload.
        if version == "1.0" or any(reg["version"] == "v2" for reg in programs.values()):
            wire = _format10(m) if version == "1.0" else canonical(m)
            _guard(
                (raw is None or raw == wire) and (checksum is None or sha256(wire).hexdigest() == checksum),
                "MANIFEST",
            )
    except (Problem, ValueError, KeyError, TypeError, AttributeError, OverflowError, IndexError) as exc:
        raise Problem(409, "SWITCH_MANIFEST") from exc


def _pg(env):
    try:
        with psycopg.connect(env.owner) as c:
            c.execute("set transaction isolation level repeatable read, read only")
            version = len(persist_pg_schema.history(c))
            rows = c.execute("""select distinct manifest->>'schema_version' from ship_p1.evidence
                   where tenant_id='DEMO'""").fetchall()
    except (RuntimeError, psycopg.Error, OSError) as exc:
        raise Problem(409, "SWITCH_SCHEMA") from exc
    _guard(all(row[0] in MANIFESTS for row in rows), "MANIFEST")
    return version


def _edge(env):
    try:
        persist_edge._check_store(env, "station")
        with closing(
            sqlite3.connect(Path(env.edge).resolve(strict=True).as_uri() + "?mode=ro", uri=True)
        ) as c:
            c.execute("pragma query_only=on")
            c.execute("begin")
            queue = c.execute("pragma user_version").fetchone()[0]
            rows = c.execute("""select s.station,m.evidence_id,m.body,m.sha256,t.state,r.packet,r.objects
                from sealed_manifest m left join local_session s using(tenant,evidence_id)
                left join transfer t using(tenant,evidence_id)
                left join trusted_receipt r using(tenant,evidence_id) where m.tenant='DEMO'""").fetchall()
    except (RuntimeError, sqlite3.Error, OSError) as exc:
        raise Problem(409, "SWITCH_QUEUE") from exc
    try:
        for station, eid, body, checksum, state, packet, objects in rows:
            manifest = decode(body)
            _guard(
                station in STATIONS
                and manifest["station_id"] == station
                and manifest["evidence_id"] == eid
                and manifest["schema_version"] == "1.1"
                and canonical(manifest) == body
                and sha256(body).hexdigest() == checksum
                and state is not None,
                "MANIFEST",
            )
            if packet is not None:
                _guard(
                    verify(json.loads(packet), manifest, "DEMO", json.loads(objects), env.keys), "MANIFEST"
                )
            else:
                _guard(state != "VERIFIED", "MANIFEST")
    except (ValueError, TypeError, KeyError, AttributeError, Problem) as exc:
        raise Problem(409, "SWITCH_MANIFEST") from exc
    return queue, len(rows)


def _ready(components, pg, queue, free):
    for component in components.values():
        _guard(pg in component["pg"], "SCHEMA")
        _guard(queue in component["queue"], "QUEUE")
        _guard(set(MANIFESTS).issubset(component["manifests"]), "MANIFEST")
        _guard(free >= component["min_disk_bytes"], "NO_SPACE")


def preflight(env, versions):
    programs = _components(versions)
    try:
        free = shutil.disk_usage(env.root).free
    except OSError as exc:
        raise Problem(409, "SWITCH_NO_SPACE") from exc
    pg = _pg(env)
    queue, count = _edge(env)
    _ready(programs, pg, queue, free)
    return dict(
        ok=True,
        versions=dict(versions),
        components=[dict(_info(item), target=key) for key, item in programs.items()],
        pg=pg,
        queue=queue,
        free_bytes=free,
        manifests=list(MANIFESTS),
        sealed=count,
    )


def probe(env, versions):
    """Re-open the packages and exercise each selected reader against signed old material."""
    result = preflight(env, versions)
    try:
        raw, packet, objects, ring = env.timeproof.legacy
        legacy = project(raw, packet, objects, ring)
        check_transfer(
            versions,
            legacy["station_id"],
            json.loads(raw),
            raw=raw,
            checksum=legacy["manifest_sha256"],
            evidence_id=legacy["evidence_id"],
        )
        _guard(
            legacy["schema_version"] == "1.0"
            and legacy["monotonic_known"] is None
            and legacy["manifest_sha256"] == sha256(raw).hexdigest()
            and legacy["receipt_verified"],
            "PROBE",
        )
        for site in STATIONS:
            parts = [{"size": entry["bytes"]} for entry in objects]
            row = dict(station=site, state="SEALED", parts=parts, verified=True, frozen=False)
            source = {"rows": [row]}
            output = archive(versions, site, source)
            _guard(
                output["rows"][0]["parts"] == parts and "summary" not in source and "inspection" not in row,
                "PROBE",
            )
            if versions["service"] == versions[site] == "v2":
                _guard(
                    output["summary"]
                    == dict(
                        rows=1, verified=1, pending=0, frozen=0, bytes=sum(part["size"] for part in parts)
                    ),
                    "PROBE",
                )
            else:
                _guard(source == output, "PROBE")
        result["legacy_verified"] = True
        return result
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, Problem) as exc:
        raise Problem(409, "SWITCH_PROBE") from exc

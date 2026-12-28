"""Reconcile while the owner lock is held and before accepting new work."""

import json

import av

from core.common import Problem, digest, now, utc
from edge.manifest import canonical
from edge.runtime import transaction
from edge.seal import fingerprint, resolve


def preserve(temp):
    # Recovery copies never replace an original or enter a manifest automatically.
    derived = temp.with_name(temp.name + ".recovered.png")
    try:
        if not derived.exists():
            with av.open(str(temp), format="mpegts") as inp:
                frame = next(inp.decode(video=0))
                with derived.open("xb") as f:
                    frame.to_image().save(f, "PNG")
        return derived.name
    except (OSError, ValueError, StopIteration, av.error.FFmpegError):
        return None


def recover(path, boot, keys=None, confirm=None):
    from edge.cleanup import restart

    pending = restart(path, boot, confirm)

    root = path.parent
    log = pending
    known = set()
    with transaction(path) as c:
        c.execute(
            """update transfer set lease_epoch=lease_epoch+1,lease_owner=null where exists
        (select 1 from transfer_lease l where l.tenant=transfer.tenant and l.evidence_id=transfer.evidence_id and l.boot_id<>?)""",
            (boot,),
        )
        c.execute("delete from transfer_lease where boot_id<>?", (boot,))

        def note(st, eid, aid, rel, why, derived=None):
            log.append(
                dict(station=st, evidence_id=eid, asset_id=aid, path=rel, reason=why, derived=derived)
            )
            c.execute(
                "insert into recovery_log values(?,?,?,?,?,?,?,?)",
                (boot, st, eid, aid, rel, why, utc(now()), derived),
            )

        for row in c.execute("select * from local_session where tenant='DEMO'").fetchall():
            st = row["station"]
            eid = row["evidence_id"]
            bad = False
            frozen = c.execute("select * from transfer where evidence_id=?", (eid,)).fetchone()
            sealed = c.execute("select * from sealed_manifest where evidence_id=?", (eid,)).fetchone()
            assets = c.execute(
                "select * from local_asset where evidence_id=? order by seq", (eid,)
            ).fetchall()
            expected = []
            if sealed:
                try:
                    m = json.loads(sealed["body"])
                    if (
                        canonical(m) != sealed["body"]
                        or m["evidence_id"] != eid
                        or digest(m) != sealed["sha256"]
                        or frozen
                        and frozen["manifest_sha256"] != sealed["sha256"]
                    ):
                        raise ValueError
                    expected = [(a["asset_id"], a["seq"], a["bytes"], a["sha256"]) for a in m["assets"]]
                    if frozen and frozen["state"] == "VERIFIED":
                        from edge.verify import verify

                        r = c.execute(
                            "select * from trusted_receipt where evidence_id=?", (eid,)
                        ).fetchone()
                        if not r or not keys:
                            raise ValueError
                        packet = json.loads(r["packet"])
                        if packet["body"]["receipt_id"] != frozen["receipt_ref"]:
                            raise ValueError
                        verify(packet, m, row["tenant"], json.loads(r["objects"]), keys)
                except (Problem, ValueError, KeyError, TypeError):
                    note(st, eid, None, None, "MANIFEST_OR_RECEIPT")
                    bad = True
            elif row["state"] == "SEALED" or frozen:
                note(st, eid, None, None, "MISSING_MANIFEST")
                bad = True
            actual = []
            for a in assets:
                aid = a["asset_id"]
                rel = a["rel_path"]
                known.update([rel, rel + ".part"])
                try:
                    file = resolve(root, rel)
                    temp = file.with_name(file.name + ".part")
                    if temp.is_file():
                        note(st, eid, aid, rel, "RESIDUAL", preserve(temp) if ".ts." in temp.name else None)
                        bad = True
                    if not file.is_file():
                        permit = c.execute(
                            "select 1 from released_copy where evidence_id=? and asset_id=?", (eid, aid)
                        ).fetchone()
                        if permit and frozen and frozen["state"] == "VERIFIED":
                            actual.append((aid, a["seq"], a["file_size"], a["sha256"]))
                            continue
                        if not temp.exists():
                            note(st, eid, aid, rel, "MISSING")
                        bad = True
                        continue
                    n, h = fingerprint(file)
                    actual.append((aid, a["seq"], n, h))
                    if a["state"] in ("EXPECTED", "CLOSED") and not sealed and n:
                        c.execute(
                            "update local_asset set file_size=?,sha256=?,state='HASHED' where evidence_id=? and asset_id=?",
                            (n, h, eid, aid),
                        )
                        note(st, eid, aid, rel, "REHASHED_UNSEALED")
                    elif (n, h) != (a["file_size"], a["sha256"]) or a["state"] != "HASHED":
                        note(st, eid, aid, rel, "CONTENT_MISMATCH")
                        bad = True
                except (Problem, OSError):
                    note(st, eid, aid, rel, "UNREADABLE")
                    bad = True
            if sealed and actual != expected:
                note(st, eid, None, None, "SET_MISMATCH")
                bad = True
            if row["state"] in ("STARTING", "RECORDING", "CLOSING"):
                note(st, eid, None, None, "INTERRUPTED")
                bad = True
            if bad:
                c.execute(
                    "update local_session set state='QUARANTINED',revision=revision+1 where evidence_id=?",
                    (eid,),
                )
                c.execute("update transfer set state='QUARANTINED',frozen=1 where evidence_id=?", (eid,))
            elif sealed and row["state"] == "SEALED" and not frozen:
                c.execute(
                    "insert into transfer(tenant,evidence_id,manifest_sha256,state) values('DEMO',?,?,'HASHED')",
                    (eid, sealed["sha256"]),
                )
                note(st, eid, None, None, "REQUEUED")
        for p in (root / "recordings").rglob("*"):
            if (
                p.is_file()
                and p.relative_to(root).as_posix() not in known
                and not p.name.endswith(".recovered.png")
            ):
                parts = p.relative_to(root / "recordings").parts
                note(
                    parts[1] if len(parts) > 2 else "*",
                    None,
                    None,
                    p.relative_to(root).as_posix(),
                    "ORPHAN",
                )
    return log

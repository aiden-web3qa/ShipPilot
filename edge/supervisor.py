"""Own the lab station for the process lifetime, independent of browser connections."""

import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from core.common import now, require, utc
from edge.db import SQL, connect
from edge.devices.control import CONFIG, Owner, self_test
from edge.media.capture import tick
from edge.pilot import config
from edge.runtime import bump, event, load, store, transaction
from edge.scale.service import replay


class Supervisor:
    def __init__(self, local, lookup=None):
        self.local = local
        self.lookup = lookup
        self.folder = local.path.parent / "recordings"
        self.folder.mkdir(exist_ok=True)
        self.owner = Owner(local.path.with_suffix(".owner"))
        self.checks = {}
        self.generations = {}
        self.jobs = {}
        self.inject = {}
        self.reset = {}
        self.simulated_usage = None
        self.previews = {}
        self.offline = set()
        self.pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="station")
        try:
            with connect(local.path) as c:
                c.executescript((SQL / "runtime.sql").read_text("utf8"))
                c.executescript((SQL / "evidence.sql").read_text("utf8"))
                for station in CONFIG["stations"]:
                    c.execute(
                        """insert into station_state values('DEMO',?,1,1,?,'{}',null,'UNREADY') on conflict(tenant,station)
                     do update set boot_id=excluded.boot_id,controller_epoch=controller_epoch+1,revision=revision+1,status='UNREADY'""",
                        (station, local.boot),
                    )
                    self.generations[station] = c.execute(
                        "select controller_epoch from station_state where tenant='DEMO' and station=?",
                        (station,),
                    ).fetchone()[0]
            from edge.reconcile import recover

            self.recovery = recover(
                local.path,
                local.boot,
                getattr(local, "receipt_keys", None),
                getattr(local, "confirm_release", None),
            )
            if getattr(local, "persistent", False):
                # Only interrupted captures without a manifest or transfer can be
                # resolved by the duty workflow. Never waive a sealed-file error.
                with transaction(local.path) as c:
                    local.isolated = {
                        r[0]
                        for r in c.execute("""
                        select l.evidence_id from local_session l
                        left join sealed_manifest m using(tenant,evidence_id)
                        left join transfer t using(tenant,evidence_id)
                        where l.tenant='DEMO' and l.state='QUARANTINED'
                        and m.evidence_id is null and t.evidence_id is null""")
                    }
            for station in self.generations:
                self.check(station, startup=True)
            local.supervisor = self
        except Exception:
            self.close()
            raise

    def close(self):
        for stop, _ in list(self.jobs.values()):
            stop.set()
        self.pool.shutdown(wait=True)
        self.owner.close()

    def epoch(self, station):
        return self.generations[station]

    def problems(self, station):
        return self.checks[station]["issues"] + (["DISK_LOW"] if self.storage()["action"] == "STOP" else [])

    def check(self, station, fault=None, startup=False):
        require(station in self.generations, 404, "UNKNOWN_STATION")
        with self.local.lock:
            with transaction(self.local.path) as c:
                busy = c.execute(
                    "select 1 from local_session where station=? and state in ('STARTING','RECORDING','CLOSING')",
                    (station,),
                ).fetchone()
                require(not busy or startup, 409, "STATION_BUSY")
                backlog = c.execute(
                    """select count(*) from local_session join transfer using(tenant,evidence_id)
                      where station=? and transfer.state!='VERIFIED'""",
                    (station,),
                ).fetchone()[0]
                last = c.execute(
                    "select max(last_good) from device_check where station=?", (station,)
                ).fetchone()[0]
            d = self_test(self.folder, station, fault)
            unsafe = any(
                r["station"] in ("*", station)
                and r["reason"] != "REQUEUED"
                and r.get("evidence_id") not in getattr(self.local, "isolated", ())
                for r in self.recovery
            )
            if busy or unsafe or any(self.folder.glob(station + "-*.part")):
                d["issues"].append("RECOVERY_REQUIRED")
            at = utc(now())
            d.update(
                at=at,
                epoch=self.epoch(station),
                last_good=last if d["issues"] else at,
                backlog=backlog,
                fallback=config()["stations"][station]["fallback"],
            )
            with transaction(self.local.path) as c:
                c.execute(
                    "insert into device_check values(?,?,?,?,?)",
                    (station, at, self.local.boot, json.dumps(d), d["last_good"]),
                )
                c.execute("update station_state set revision=revision+1 where station=?", (station,))
            self.checks[station] = d
            return d

    def first(self, sid, epoch, revision, ms, size, side=True):
        with transaction(self.local.path) as c:
            row = c.execute(
                "select * from local_session where session_id=? and tenant='DEMO'", (sid,)
            ).fetchone()
            if (
                not row
                or row["state"] != "STARTING"
                or row["controller_epoch"] != epoch
                or row["revision"] != revision
                or row["boot_id"] != self.local.boot
                or self.epoch(row["station"]) != epoch
                or not size
            ):
                return False
            row, d = load(c, sid)
            latency = ms - d["t0"]
            if not 0 <= latency <= 1000:
                return False
            if not side:
                d["gaps"].append("SIDE_LOST")
            for i, v in enumerate(d["views"]):
                if not i or side:
                    v.update(writing=True, last_frame_ms=ms)
            d.update(t1=ms, delay_ms=latency)
            event(c, row, "FIRST_FRAME", dict(t0=d["t0"], t1=ms, bytes=size, delay_ms=latency), ms)
            bump(c, row, "RECORDING")
            store(c, row, d)
            return True

    def fault(self, sid, code):
        with self.local.lock, transaction(self.local.path) as c:
            row, d = load(c, sid)
            if (
                row["state"] not in ("STARTING", "RECORDING", "CLOSING")
                or row["boot_id"] != self.local.boot
            ):
                return
            for v in d["views"]:
                v["writing"] = False
            d["issues"].append(code)
            event(c, row, "MEDIA_FAULT", dict(reason=code))
            bump(c, row, "QUARANTINED")
            store(c, row, d)
            self.checks[row["station"]]["issues"].append(code)

    def start(self, row, d):
        sid = row["session_id"]
        stop = Event()
        # A disposable, local-only rehearsal can install a bound recorder on this
        # supervisor instance. Never select input from a scan payload or request.
        recorder = getattr(self, "import_recorder", self._record)
        self.jobs[sid] = (stop, self.pool.submit(recorder, row, d, stop))
        if self.lookup:
            self.pool.submit(self._match, row, d)

    def _match(self, row, d):
        try:
            result = self.lookup(row, d)
        except Exception:
            result = {"candidates": [], "truncated": False}
        with transaction(self.local.path) as c:
            current, meta = load(c, row["session_id"])
            if current["boot_id"] != self.local.boot or current["state"] not in ("RECORDING", "STARTING"):
                return
            meta["lookup"] = result
            event(c, current, "LOOKUP", dict(count=len(result["candidates"])))
            store(c, current, meta)

    def stop(self, sid):
        if sid in self.jobs:
            signal, future = self.jobs[sid]
            signal.set()
            future.result(timeout=90)
            self.jobs.pop(sid, None)
            self.previews.pop(sid, None)

    def _record(self, row, data, stop):
        from edge.media.timeline import Timeline
        from edge.seal import Archive, Pair

        sid = row["session_id"]
        station = row["station"]
        fault = self.inject.get(station)
        label = "B" if data["scan"]["local_ticket_id"].upper().startswith("B") else "A"
        clips = {}
        archive = Archive(self.local.path, row, data)
        closed = []
        reader = None
        try:
            if fault == "timeout":
                stop.wait(1.03)
                self.fault(sid, "FIRST_FRAME_TIMEOUT")
                return
            if fault == "encoder":
                raise RuntimeError("ENCODER")
            start = tick()
            for view in ("top", "side"):
                if view == "side" and fault == "side_loss":
                    continue
                clips[view] = Pair(archive, view, start)
            # Keep a thread-local, read-only WAL connection. Each Timeline.read
            # consumes one SELECT, releasing its snapshot before encoding.
            reader = sqlite3.connect(
                self.local.path.resolve(strict=True).as_uri() + "?mode=ro", uri=True, isolation_level=None
            )
            reader.row_factory = sqlite3.Row
            reader.execute("pragma query_only=on")
            n = 0
            paused = {}
            while True:
                ending = stop.is_set()
                timeline = Timeline.read(reader, sid)
                if n > 0:
                    for view, p in list(clips.items()):
                        restart = self.reset.pop((station, view), None)
                        if restart and view == "side":
                            closed.append(p.close(label))
                            paused[view] = (p.last, tick() + restart)
                            del clips[view]
                        elif tick() - p.last > 350 or restart:
                            closed.append(p.close(label))
                            new = tick()
                            archive.gaps.append(f"{view}:{p.last}-{new}:CLOCK_RESET")
                            clips[view] = Pair(archive, view, new)
                    for view, (last, due) in list(paused.items()):
                        new = tick()
                        if new >= due or ending:
                            archive.gaps.append(f"{view}:{last}-{new}:RECONNECT")
                            if new >= due:
                                clips[view] = Pair(archive, view, new)
                            del paused[view]
                sizes = {k: clip.append(label, timeline) for k, clip in clips.items()}
                t = tick()
                if n == 0 and not self.first(
                    sid, row["controller_epoch"], row["revision"], t, sizes["top"], "side" in sizes
                ):
                    self.fault(sid, "FIRST_FRAME_TIMEOUT")
                    return
                if n % 4 == 0:
                    from base64 import b64encode
                    from io import BytesIO

                    thumb = {}
                    for camera, capture in clips.items():
                        buf = BytesIO()
                        capture.stamped.latest.save(buf, format="JPEG", quality=76)
                        thumb[camera] = "data:image/jpeg;base64," + b64encode(buf.getvalue()).decode()
                    self.previews[sid] = thumb
                    with transaction(self.local.path) as c:
                        current, d = load(c, sid)
                        for v in d["views"]:
                            if v["writing"]:
                                v["last_frame_ms"] = t
                        d["bytes"] = sizes
                        store(c, current, d)
                n += 1
                if ending:
                    break
                stop.wait(max(0, (clips["top"].last + 100 - tick()) / 1000))
            for pair in clips.values():
                closed.append(pair.close(label))
            with transaction(self.local.path) as c:
                current, d = load(c, sid)
                if current["boot_id"] != self.local.boot:
                    return
                for v in d["views"]:
                    v["writing"] = False
                d["clips"] = closed
                event(c, current, "CLIPS_CHECKED", dict(clips=closed))
                store(c, current, d)
            if current["state"] == "CLOSING":
                archive.commit()
        except Exception as e:
            self.fault(
                sid,
                "ENCODER_FAILED"
                if fault == "encoder"
                else "RECORDING_FAILED_" + getattr(e, "code", type(e).__name__),
            )
            if fault != "encoder":
                import logging

                logging.getLogger("station").exception("capture error %s", sid)
        finally:
            if reader is not None:
                reader.close()
            for pair in clips.values():
                try:
                    pair.release()
                except (ValueError, OSError):
                    pass

    def storage(self):
        from edge.capacity import measure

        return measure(self.local.path, self.simulated_usage)

    def replay(self, sid, scenario, measurements=None):
        if scenario == "standard":
            for value in (2251, 2306, 2268):
                with transaction(self.local.path) as c:
                    active, d = load(c, sid)
                    require(active["state"] == "RECORDING" and not d.get("weight"), 409, "REWEIGH_FIRST")
                    event(c, active, "READING", dict(g=value))
                time.sleep(0.1)
        with transaction(self.local.path) as c:
            replay(c, sid, scenario, measurements)

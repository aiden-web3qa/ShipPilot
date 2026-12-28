"""Single-node backup coordinator. Only a verified new generation may become active."""

import os
import secrets
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from core.common import Problem, now, require, utc
from lab.runtime import Laboratory
from pilot import continuity, persist_identity
from pilot import persist_archive as ar
from pilot import persist_pg as pg
from pilot.persist_check import check_accounts, close_permits, comparable, crosscheck, idle
from worker.anchor import anchor_once


def stamp():
    return utc(now())


def _recent(when, minutes):
    return bool(when) and timedelta(0) <= now() - datetime.fromisoformat(when) < timedelta(minutes=minutes)


def guard(condition, code):
    require(condition, 409, code)


def validate_reason(value):
    require(
        isinstance(value, str) and value.isprintable() and 4 <= len(value.strip()) <= 200, 422, "REASON"
    )
    return value.strip()


@contextmanager
def locked(home):
    home.mkdir(parents=True, exist_ok=True)
    ar.safe(home)
    with (home / "identity.lock").open("a+b") as fh:
        fh.seek(0)
        try:
            if os.name=="nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("本机工作台已打开，请勿同时操作同一个数据目录。") from exc
        yield


def home_path():
    return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ShipPilot"


@contextmanager
def open_generation(folder, key, secret, fresh=False, restore=None):
    business = folder / "business"
    if fresh:
        business.mkdir(parents=True, exist_ok=False)
    else:
        ar.safe(business)
        guard((business / "station.sqlite3").is_file(), "MISSING_STATION")
        if restore is None:
            guard((folder / "pg/cluster.json").is_file(), "MISSING_PG")
    with pg.cluster(folder / "pg", secret) as owner:
        if restore is not None:
            guard(pg.migrate(owner), "RESTORE_TARGET")
            pg.restore(owner, restore)
        keys = ar.Keys(business, key, fresh)
        env = Laboratory(owner, business, pilot=True, durable_key=keys, restored=restore is not None)
        try:
            close_permits(owner)
            env.freeze = threading.Lock()
            yield env
        finally:
            env.supervisor.close()


class Repository:
    env: Any
    station_feed: Path | None = None
    network_home: Path | None = None
    network_fixture: bool = False

    def __init__(self, home, backup_root=None, *, interval=10, keep=14, witness_root=None):
        self.home = Path(home).resolve()
        self.accounts = self.home / "accounts.sqlite3"
        self.generations = self.home / "generations"
        self.control = self.home / "storage.bin"
        self.external = backup_root is not None
        self.interval = interval
        self.keep = keep
        guard(1 <= interval <= 15 and 2 <= keep <= 120, "INVALID_CONFIG")
        guard(not (self.home / "ISOLATED").exists(), "ISOLATED")
        ar.safe(self.control)
        secret = self.home / "storage.key"
        if not secret.exists():
            guard(not self.control.exists() and not self.generations.exists(), "MISSING_KEY")
            ar.atomic(secret, secrets.token_bytes(32))
        ar.safe(secret)
        self.key = secret.read_bytes()
        guard(len(self.key) == 32, "KEY")
        if self.control.exists():
            self.data = ar.read(self.control, self.key, "control-v1")
            guard(self.data["format"] == 1 and self.data["version"] <= pg.VERSION, "SCHEMA_NEWER")
        else:
            guard(not self.generations.exists(), "MISSING_CONTROL")
            self.data = dict(
                format=1,
                version=pg.VERSION,
                install=uuid4().hex,
                active="",
                password=secrets.token_hex(32),
                epoch=0,
                backups=[],
                pending=None,
                events=[],
                last_error="",
                last_auto=None,
                clean=True,
            )
            self.save()
        configured = self.data.get("destination")
        if backup_root is None and configured:
            backup_root = configured
            self.external = True
        if backup_root is not None:
            base = Path(backup_root)
            guard(
                base.is_absolute()
                and not base.resolve().is_relative_to(self.home)
                and not self.home.is_relative_to(base.resolve()),
                "UNSAFE_DESTINATION",
            )
        else:
            base = self.home / "backups"
        if configured:
            guard(base.resolve() == Path(configured).resolve(), "DESTINATION_CHANGED")
        if self.external and not configured:
            guard(not self.data["backups"], "DESTINATION_CHANGED")
            self.data["destination"] = str(base)
            self.save()
        self.base = base / self.data["install"]
        self.witness: Path
        continuity.configure(self, witness_root)
        self.generations.mkdir(exist_ok=True)
        self.env = None
        self.stopped = threading.Event()

    def save(self):
        ar.store(self.control, self.key, "control-v1", self.data)

    def _clear_scratch(self, ident):
        # Only clean directories pre-registered in the authenticated installation state.
        authorized = self.data.get("scratch", [])
        guard(ident in authorized, "SCRATCH_OWNER")
        path = self.home / ("scratch-" + ar.valid_id(ident))
        if path.exists():
            ar.safe(path)
            guard(path.resolve().parent == self.home, "SCRATCH_OWNER")
            for _ in ar.files(path):
                pass
            pgroot = path / "trial/pg"
            if (pgroot / "data/postmaster.pid").exists():
                guard((pgroot / "cluster.json").is_file(), "DATABASE_BUSY")
                with pg.cluster(pgroot, self.data["password"]):
                    pass
            shutil.rmtree(path)
        authorized.remove(ident)
        self.save()

    @contextmanager
    def scratch(self):
        ident = uuid4().hex
        path = self.home / ("scratch-" + ident)
        guard(not path.exists(), "SCRATCH_OWNER")
        self.data.setdefault("scratch", []).append(ident)
        self.save()
        try:
            path.mkdir()
            yield path
        finally:
            self._clear_scratch(ident)

    def event(self, action, actor="system", ident="", reason=""):
        events = self.data["events"]
        events.insert(0, dict(at=stamp(), action=action, actor=actor, id=ident, reason=reason))
        try:
            self.save()
        except Exception:
            events.pop(0)
            raise

    def _commit_pending(self, pending, action, actor="system", ident="", reason=""):
        # A later failure log must never commit a rejected approval or cancellation.
        previous = self.data["pending"]
        self.data["pending"] = pending
        try:
            self.event(action, actor, ident, reason)
        except Exception:
            self.data["pending"] = previous
            raise
        if self.env:
            self.env.paused = bool(pending and pending["approved"])

    def pending(self):
        p = self.data["pending"]
        if p and not p.get("at", "") <= stamp() < p["expires"]:
            self._commit_pending(None, "expired", ident=p["id"])
            return None
        return p

    def change(self):
        p = self.pending()
        guard(not p or not p["approved"], "PENDING_CHANGE")
        self.data["epoch"] += 1
        try:
            if p:
                self._commit_pending(None, "invalidated", ident=p["id"])
            else:
                self.save()
        except Exception:
            self.data["epoch"] -= 1
            raise

    def get(self, ident):
        ar.valid_id(ident)
        for info in self.data["backups"]:
            if info["id"] == ident:
                return info
        raise Problem(404, "BACKUP_MISSING")

    def eligible(self, r):
        return r["epoch"] == self.data["epoch"] and r["generation"] == self.data["active"]

    def state(self):
        try:
            free = shutil.disk_usage(self.base).free
        except OSError:
            free = 0
        current = self.pending()
        last = self.data["last_auto"]
        healthy = free >= 32 * 1024 * 1024 and not self.data["last_error"] and _recent(last, 15)
        return dict(
            active=self.data["active"],
            interval_minutes=self.interval,
            keep=self.keep,
            external=self.external,
            healthy=healthy,
            last_error=self.data["last_error"],
            last_auto=last,
            free_bytes=free,
            version=self.data["version"],
            backups=[
                {k: r[k] for k in ("id", "kind", "at", "bytes", "verified_at", "drill")}
                | dict(eligible=self.eligible(r))
                for r in self.data["backups"]
            ],
            pending=current,
            events=self.data["events"][:100],
        )

    def verify(self, record, target=None):
        ident = record["id"]
        folder = self.base / ident
        guard(folder.is_dir(), "BACKUP_MISSING")
        try:
            ar.safe(self.base)
            info = ar.unpack(folder, self.key, ident, target)
            guard(info["install"] == self.data["install"], "BACKUP_INVALID")
            guard(
                all(info[k] == record[k] for k in ("id", "epoch", "generation", "at", "kind", "checks")),
                "BACKUP_INVALID",
            )
        except Exception as exc:
            raise Problem(409, "BACKUP_INVALID") from exc
        record["verified_at"] = stamp()

    def rotate(self):
        protected = (self.data["pending"] or {}).get("id")
        reserved = (self.data.get("switching", {}).get("pending") or {}).get("backup_id")
        entries = self.data["backups"]
        # Keep the newest automatic cadence separate from ad hoc copies.
        for kind in ("automatic", "manual"):
            older = [x for x in entries if ("manual" if x["kind"] == "manual" else "automatic") == kind]
            for r in older[self.keep :]:
                if r["id"] in (protected, reserved):
                    continue
                target = self.base / ar.valid_id(r["id"])
                witness = continuity.location(self, r) if r.get("witness") else None
                if witness and witness.exists():
                    continuity.load(self, r)
                if target.exists():
                    ar.safe(target)
                    guard(target.resolve().parent == self.base.resolve(), "UNSAFE_DESTINATION")
                    # Only delete an authenticated bundle owned by this installation.
                    self.verify(r)
                    for p in target.iterdir():
                        ar.safe(p)
                        p.unlink()
                    target.rmdir()
                if witness:
                    witness.unlink(missing_ok=True)
                entries.remove(r)
                self.save()

    def backup(self, kind, actor="system"):
        env = self.env
        idle(env)
        check_accounts(self.accounts, self.data["install"])
        self.base.mkdir(exist_ok=True, parents=True)
        guard(not self.base.resolve().is_relative_to(self.generations.resolve()), "UNSAFE_DESTINATION")
        ar.safe(self.base)
        ar.safe(self.base.parent)
        guard(shutil.disk_usage(self.base).free >= 32 * 1024 * 1024, "NO_SPACE")
        anchor_once(env.dsns["anchor"], "DEMO", env.vault, env.anchor_sign)
        from pilot.continuity_inventory import inventory

        projection = inventory(env)
        continuity.protect(self, projection)
        info = dict(
            id=uuid4().hex,
            kind=kind,
            at=stamp(),
            epoch=self.data["epoch"],
            generation=self.data["active"],
            checks=crosscheck(env),
            install=self.data["install"],
        )
        packet = continuity.baseline(self, info, env, projection)
        with self.scratch() as scratch:
            pg.dump(env.owner, scratch / "postgres")
            ar.snapshot(self.accounts, scratch / "accounts.sqlite3", True)
            sources = [("accounts.sqlite3", scratch / "accounts.sqlite3")]
            sources.extend(
                ("postgres/" + p.relative_to(scratch / "postgres").as_posix(), p)
                for p in ar.files(scratch / "postgres")
            )
            sources.extend(ar.business_sources(env, scratch / "sqlite"))
            info["files"] = len(sources)
            size = ar.pack(self.base, self.key, info, sources)
        record = dict(info, bytes=size, verified_at=stamp(), drill=None)
        continuity.publish(self, record, packet)
        self.data["backups"].insert(0, record)
        self.data["last_error"] = ""
        if kind in ("auto", "shutdown"):
            self.data["last_auto"] = info["at"]
        self.event("backup", actor, info["id"], kind)
        self.rotate()
        return record

    def materialize(self, r, folder):
        start = time.monotonic()
        with self.scratch() as dest:
            self.verify(r, dest)
            check_accounts(dest / "accounts.sqlite3", self.data["install"])
            folder.mkdir(parents=True, exist_ok=False)
            os.rename(dest / "business", folder / "business")
            with open_generation(
                folder, self.key, self.data["password"], restore=dest / "postgres"
            ) as test:
                if r.get("witness"):
                    guard(not continuity.compare_restored(self, r, test), "RECOVERY_MISMATCH")
                state = crosscheck(test)
                guard(comparable(state) == comparable(r["checks"]), "RECOVERY_MISMATCH")
        return dict(
            **comparable(state),
            at=stamp(),
            seconds=round(time.monotonic() - start, 3),
            files=r["files"],
            consistent=True,
        )

    def drill(self, r, actor):
        with self.scratch() as tmp:
            r["drill"] = self.materialize(r, Path(tmp) / "trial")
        self.event("drill", actor, r["id"])

    def admin_valid(self, p):
        import sqlite3
        from contextlib import closing

        from pilot.accounts import _directory

        # A second Accounts constructor would terminate the approver's offline session.
        with closing(sqlite3.connect(self.accounts.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("begin")
            users = _directory(db)
        return any(
            row["username"] == p["username"]
            and row["revision"] == p["revision"]
            and row["enabled"]
            and (not row["expires_at"] or row["expires_at"] > stamp())
            and not row["locked_until"]
            and not row["must_change"]
            and row["roles"] == ["ADMIN"]
            for row in users
        )

    def decide(self, b, user, offline=False):
        action = b["action"]
        who = user["username"]
        if action == "backup" and not offline:
            guard(not self.pending(), "PENDING_CHANGE")
            self.backup("manual", who)
            return
        ident = b.get("id")
        r = self.get(ident)
        if action == "verify":
            self.verify(r)
            self.event("verify", who, ident)
            return
        if action == "drill":
            self.drill(r, who)
            return
        reason = validate_reason(b.get("reason"))
        p = self.pending()
        if action == "cancel":
            guard(p and p["id"] == ident, "PENDING_CHANGE")
            self._commit_pending(None, "cancel", who, ident, reason)
            return
        guard(action in ("request", "approve"), "FIELDS")
        from pilot.switch_policy import draining, isolated

        switching = self.data.get("switching", {})
        guard(not draining(switching) and not isolated(switching), "SWITCH_BUSY")
        guard(self.eligible(r), "NEWER_STATE")
        if r.get("witness"):
            continuity.load(self, r)
        guard(r["drill"] and r["drill"]["consistent"], "DRILL_REQUIRED")
        if not offline:
            idle(self.env)
        self.verify(r)
        if action == "request":
            guard(not p, "PENDING_CHANGE")
            requested = now()
            decision = dict(
                id=ident,
                actor=who,
                reason=reason,
                at=utc(requested),
                expires=utc(requested + timedelta(minutes=30)),
                approved=False,
                requester=dict(username=who, revision=user["revision"]),
            )
        else:
            guard(p and p["id"] == ident and not p["approved"], "PENDING_CHANGE")
            require(p["actor"] != who, 403, "SAME_OPERATOR")
            guard(self.admin_valid(p["requester"]), "PENDING_CHANGE")
            if not offline:
                safety = self.backup("safety", who)
                guard(comparable(r["checks"]) == comparable(safety["checks"]), "NEWER_STATE")
                if r.get("witness"):
                    from pilot.continuity_inventory import diff

                    guard(not diff(continuity.load(self, r), continuity.load(self, safety)), "NEWER_STATE")
            approver = dict(username=who, revision=user["revision"])
            guard(
                self.admin_valid(p["requester"]) and self.admin_valid(approver) and self.pending() == p,
                "PENDING_CHANGE",
            )
            decision = dict(p, approved=True, approver=approver)
        self._commit_pending(decision, action, who, ident, reason)

    def http(self, req, user, b):
        require("accounts" in user["permissions"], 403, "ACCOUNT_DENIED")
        if req.method == "GET" and req.url.path == "/storage/state":
            return self.state()
        require(
            req.method == "POST"
            and req.url.path == "/storage/actions"
            and isinstance(b.get("action"), str),
            422,
            "FIELDS",
        )
        try:
            self.decide(b, user)
        except Problem as exc:
            if exc.code in ("BACKUP_INVALID", "BACKUP_MISSING", "NO_SPACE"):
                self.data["last_error"] = exc.code
                self.event("failed", user["username"], reason=exc.code)
            raise
        except Exception as exc:
            self.data["last_error"] = "RECOVERY_FAILED"
            self.event("failed", user["username"], reason=type(exc).__name__)
            raise Problem(409, "RECOVERY_FAILED") from exc
        return self.state()

    def due(self, kind="auto", force=False):
        if (self.pending() or {}).get("approved"):
            return False
        last = self.data["last_auto"]
        if not force and _recent(last, self.interval):
            return False
        try:
            self.backup(kind)
            return True
        except Exception as exc:
            error = exc.code if isinstance(exc, Problem) else "BACKUP_FAILED"
            if self.data["last_error"] != error:
                self.data["last_error"] = error
                self.event("failed", reason=error)
            return False

    def _schedule(self):
        while not self.stopped.wait(30):
            with self.env.freeze:
                if self.stopped.is_set():
                    return
                try:
                    from pilot.switchboard import monitor

                    monitor(self)
                    if getattr(self, "fault_incomplete", False) or getattr(self, "fault_dirty", False):
                        from pilot.fault import reconcile

                        reconcile(self)
                    self.due()
                except OSError:
                    self.data["last_error"] = "BACKUP_FAILED"

    def _stage(self):
        old = self.data["active"]
        if old:
            ar.valid_id(old)
            guard(self.accounts.is_file(), "ACCOUNT_STORE")
        if self.accounts.exists():
            ar.safe(self.accounts)
            persist_identity.migrate(self.accounts, self.data["install"], allow_legacy=not old)
        p = self.pending()
        if p and p["approved"]:
            r = self.get(p["id"])
            if self.admin_valid(p["requester"]) and self.admin_valid(p["approver"]) and self.eligible(r):
                ident = uuid4().hex
                self.materialize(r, self.generations / ident)
                guard(
                    self.pending() == p
                    and self.admin_valid(p["requester"])
                    and self.admin_valid(p["approver"]),
                    "PENDING_CHANGE",
                )
                return ident, "restore", p["id"]
            self._commit_pending(None, "invalidated", ident=p["id"])
        if not old:
            return uuid4().hex, "init", ""
        path = self.generations / old
        ar.safe(path)
        if self.data["version"] < pg.VERSION:
            guard(not (path / "pg/data/postmaster.pid").exists(), "DATABASE_BUSY")
            for _ in ar.files(path):
                pass
            ident = uuid4().hex
            shutil.copytree(path, self.generations / ident)
            return ident, "migrate", old
        return old, "restart" if self.data["clean"] else "recovered", ""

    @contextmanager
    def live(self):
        from pilot.identity import protect

        ar.safe(self.generations)
        for scratch in reversed(list(self.data.get("scratch", []))):
            self._clear_scratch(scratch)
        ident, action, source = self._stage()
        folder = self.generations / ident
        with open_generation(folder, self.key, self.data["password"], fresh=action == "init") as env:
            if self.data.get("anchor_pin"):
                guard(continuity.pin(env) == self.data["anchor_pin"], "UNTRUSTED_KEY")
            protect(env, self.accounts)
            persist_identity.migrate(self.accounts, self.data["install"], allow_legacy=action == "init")
            crosscheck(env)
            if ident != self.data["active"]:
                self.data["previous"] = self.data["active"]
                self.data.update(
                    active=ident,
                    pending=None,
                    version=pg.VERSION,
                    epoch=self.data["epoch"] + 1,
                    last_auto=None,
                )
            self.data["clean"] = False
            self.event(action, ident=source)
            self.env = env
            env.repo = self
            from pilot.switchboard import restart as boot_components

            boot_components(self)
            from pilot.trial import install as boot_trial

            boot_trial(self)
            from pilot.fault import install as boot_faults

            boot_faults(self)
            self.stopped.clear()
            self.due(force=True)
            timer = threading.Thread(name="backup", target=self._schedule, daemon=True)
            timer.start()
            self.fleet_timer: threading.Thread | None = None
            try:
                if "fleet" in self.data:
                    from pilot.fleet import start

                    start(self)
                if (self.home / "chain" / "queue.sqlite3").exists():
                    from pilot.chain_queue import Queue

                    try:
                        self.chain = Queue(self)
                    except (OSError, ValueError, RuntimeError, Problem, sqlite3.Error):
                        # Isolate a damaged capture queue. Other desks and recovery must remain accessible.
                        # The next explicit chain request will retry and report its own failure.
                        print("原片队列未能启动，请保留原目录并联系运维。", flush=True)
                yield env
            finally:
                if getattr(self, "chain", None):
                    self.chain.close()
                    del self.chain
                self.stopped.set()
                timer.join()
                if self.fleet_timer:
                    self.fleet_timer.join()
                with env.freeze:
                    self.due("shutdown", True)
                    self.data["clean"] = self.data["last_error"] != "STATION_BUSY"
                    self.save()
                self.env = None

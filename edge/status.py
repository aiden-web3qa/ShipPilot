import json
import shutil
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from core.common import require
from edge.db import connect
from edge.ticket import Offline


class StationState:
    def __init__(self, path: Path, boot: str, public_key, config_hash):
        self.path = path
        self.boot = boot
        self.public = public_key
        self.receipt_keys: dict = {}
        self.config_hash = config_hash
        self.identities = False
        self.persistent: bool = False
        self.isolated: set[str] = set()
        self.lock = threading.RLock()
        self.history: dict[str, Offline] = {}
        self.gates: dict[tuple[str, str], Offline] = {}

    def remember(self, ctx, packet, boot):
        with self.lock:
            self._install(ctx, packet, boot)

    def _install(self, ctx, packet, boot):
        body = packet["body"]
        station = body["station_id"]
        require(body["actor_id"] == ctx.actor and boot == self.boot, 403, "WRONG_LOCAL_OPERATOR")
        scope = (ctx.tenant, station)
        gate = Offline(self.public, ctx.tenant, station, self.boot, self.config_hash)
        try:
            gate.install(packet, time.monotonic_ns() // 1000000, authenticated_at=datetime.now(UTC))
        except ValueError as exc:
            from core.common import Problem

            raise Problem(409, "REISSUE_REQUIRED") from exc
        old = self.gates.get(scope)
        if old and old.body:
            require(old.body["not_before"] <= body["not_before"], 409, "NEWER_TICKET_INSTALLED")
            if old.body["shift_ticket_id"] == body["shift_ticket_id"]:
                require(not old.revoked, 409, "REISSUE_REQUIRED")
                return
        with connect(self.path) as c:
            if self.identities:
                # A replayed issueShift skips the normal active station check.
                active = c.execute(
                    """select ticket from local_session where tenant=? and station=?
                       and state in ('STARTING','RECORDING','CLOSING')""",
                    scope,
                ).fetchone()
                require(not active or active[0] == body["shift_ticket_id"], 409, "STATION_BUSY")
            c.execute(
                """insert into station_state(tenant,station,revision,controller_epoch,boot_id,config_json,ticket_json,status)
              values(?,?,1,1,?,?,?,'READY') on conflict(tenant,station) do update set
              boot_id=excluded.boot_id,config_json=excluded.config_json,revision=revision+1,ticket_json=excluded.ticket_json,status='READY'""",
                (
                    ctx.tenant,
                    station,
                    self.boot,
                    json.dumps(
                        {
                            "digest": self.config_hash,
                            "server_time": packet["server_time"],
                            "baseline": gate.origin.isoformat(),
                            "tick_ms": gate.zero,
                        }
                    ),
                    json.dumps(packet),
                ),
            )
        self.gates[scope] = gate
        self.history[body["shift_ticket_id"]] = gate

    def handover(self, c, tenant, session, relief_actor, tick):
        from core.common import utc

        row = c.execute(
            "select ticket,boot_id,station from local_session where tenant=? and session_id=? and state in ('RECORDING','CLOSING')",
            (tenant, session),
        ).fetchone()
        if not row or row[0] not in self.history:
            raise ValueError("session missing")
        gate = self.history[row[0]]
        if (
            not gate.body
            or (tenant, row[1], row[2]) != (gate.tenant, gate.boot, gate.station)
            or tick < gate.zero
            or not relief_actor.strip()
        ):
            raise ValueError("handover scope")
        data = dict(original_actor=gate.body["actor_id"], relief_actor=relief_actor, ticket=row[0])
        c.execute(
            """insert into event_log select ?,?,coalesce(max(seq),0)+1,?,?,?,'HANDOVER',? from event_log where tenant=? and session_id=?""",
            (tenant, session, gate.boot, tick, utc(gate.instant(tick)), json.dumps(data), tenant, session),
        )

    def sync(self, ctx, reply):
        from edge.ticket import reconcile

        with self.lock, connect(self.path) as c:
            ticket = reply["shift_ticket_id"]
            gate = self.history.get(ticket)
            if not gate or gate.tenant != ctx.tenant:
                return {}
            rows = c.execute(
                """select s.session_id,min(case when e.kind='START' then e.tick_ms end),
                      max(case when e.kind in ('SEALED','ABORTED') then e.tick_ms end)
                  from local_session s left join event_log e on s.session_id=e.session_id and s.tenant=e.tenant and s.boot_id=e.boot_id
                  where s.tenant=? and s.ticket=? and s.station=? and s.state in ('SEALED','ABORTED','QUARANTINED')
                  group by s.session_id""",
                (ctx.tenant, ticket, gate.station),
            ).fetchall()
            return reconcile(c, gate, rows, reply)

    def deny(self, ctx):
        # The lab's station assertion uses the registered station ID as the certificate reference.
        with self.lock:
            gate = self.gates.get((ctx.tenant, ctx.cert))
            if gate and gate.body and gate.body["actor_id"] == ctx.actor:
                gate.revoked = True

    def offline(self, ctx, station, advance_ms=0):
        with self.lock:
            gate = self.gates.get((ctx.tenant, station))
            now = time.monotonic_ns() // 1000000 + advance_ms
            ticket = None
            if gate and gate.body and gate.can_start(ctx.actor, self.boot, now):
                ticket = gate.body["shift_ticket_id"]
            return self.read(ctx, station, False, ticket)

    def read(self, ctx, station, online, approved):
        with connect(self.path) as c:
            scope = (ctx.tenant, station)
            row = c.execute(
                "select revision,controller_epoch,boot_id,ticket_json from station_state where tenant=? and station=?",
                scope,
            ).fetchone()
            count = c.execute(
                """select count(*) from transfer join local_session using(tenant,evidence_id)
                where tenant=? and station=? and transfer.state!='VERIFIED'""",
                scope,
            ).fetchone()[0]
            wait = [
                r[0]
                for r in c.execute(
                    "select scan_id,payload from scan_inbox where tenant=? and station=? and state='WAITING' order by seq",
                    scope,
                )
                if not self.identities or json.loads(r[1]).get("_actor") == ctx.actor
            ]
            current = c.execute(
                """select session_id,data from local_session left join session_meta using(tenant,session_id) where tenant=? and station=?
                and state in ('STARTING','RECORDING','CLOSING')""",
                scope,
            ).fetchone()
        data = json.loads(row[3])["body"] if row and row[3] else None
        gate = self.gates.get((ctx.tenant, station))
        valid = bool(
            data
            and gate
            and not gate.revoked
            and data == gate.body
            and data["actor_id"] == ctx.actor
            and data["shift_ticket_id"] == approved
            and row[2] == self.boot
        )
        if (
            online
            and gate
            and gate.body
            and gate.body["actor_id"] == ctx.actor
            and gate.body["shift_ticket_id"] != approved
        ):
            gate.revoked = True
        sv = getattr(self, "supervisor", None)
        errors = sv.problems(station) if sv else []
        return dict(
            station_id=station,
            boot_id=self.boot,
            controller_epoch=row[1] if row else 1,
            station_version=row[0] if row else 1,
            state="PAUSED" if errors else (("BUSY" if current else "READY") if valid else "UNREADY"),
            online=online,
            expires_at=data["expires_at"] if valid and data else None,
            available_bytes=shutil.disk_usage(self.path.parent).free,
            backlog=count,
            pending_scan_ids=wait,
            active_session_id=(
                current[0]
                if current
                and (not self.identities or json.loads(current[1] or "{}").get("actor") == ctx.actor)
                else None
            ),
            problems=errors + ([] if valid else ["SHIFT_REQUIRED"]),
        )

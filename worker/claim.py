"""Short claims; a lost or expired lease never publishes a result."""

from uuid import uuid4

from psycopg.types.json import Jsonb

from core.db import isolated

# A scoped VERIFY task cannot follow the evidence into a different shop after
# rebinding. Legacy jobs without a shop and unbound uploads retain the all-shop gate.
# Apply the same guard to the publication transaction, including a paused worker.
_SCOPE = """not exists(select 1 from service_gate g where g.tenant_id=job.tenant_id and not g.workers_enabled
              and (job.input_ref->>'shop' is null or g.shop_id=job.input_ref->>'shop'))
              and (job.kind<>'VERIFY' or job.input_ref->>'shop' is null or (
                   exists(select 1 from service_gate g where g.tenant_id=job.tenant_id
                          and g.shop_id=job.input_ref->>'shop' and g.workers_enabled)
                   and exists(select 1 from evidence e join binding b using(tenant_id,evidence_id,mapping_version)
                          where e.tenant_id=job.tenant_id and e.evidence_id::text=job.business_key
                          and e.binding_status='BOUND' and b.ended_at is null
                          and b.order_id=job.input_ref->>'order_id'
                          and e.mapping_version::text=job.input_ref->>'mapping_version')))"""


class Queue:
    def __init__(self, dsn, tenant):
        self.dsn = dsn
        self.tenant = tenant

    def tx(self):
        return isolated(self.dsn, self.tenant, "ship_worker")

    @staticmethod
    def enqueue(c, tenant, kind, business_key, ref):
        c.execute(
            """insert into job (tenant_id,job_id,kind,business_key,input_ref,state)
                    values(%s,%s,%s,%s,%s,'WAIT') on conflict(tenant_id,kind,business_key) do nothing""",
            (tenant, uuid4(), kind, business_key, Jsonb(ref)),
        )

    def claim(self, kind, owner, seconds, limit=5):
        if seconds <= 0 or not owner:
            raise ValueError("lease")
        with self.tx() as c:
            c.execute(
                """update job set state='FAILED',last_error='LEASE_LIMIT' where kind=%s and attempts>=%s and
              ((state='RUNNING' and lease_until<=clock_timestamp()) or state='WAIT')""",
                (kind, limit),
            )
            return c.execute(
                """with candidate as (
              select tenant_id,job_id from job where kind=%s and attempts<%s and
              """
                + _SCOPE
                + """ and
              ((state='WAIT' and available_at<=clock_timestamp()) or (state='RUNNING' and lease_until<=clock_timestamp()))
              order by available_at,job_id limit 1 for update skip locked)
              update job j set state='RUNNING',lease_owner=%s,lease_epoch=j.lease_epoch+1,
                attempts=j.attempts+1,lease_until=clock_timestamp()+%s*interval '1 second'
              from candidate c where j.tenant_id=c.tenant_id and j.job_id=c.job_id returning j.*""",
                (kind, limit, owner, seconds),
            ).fetchone()

    def _update(self, lease, statement, args, publish=None):
        with self.tx() as c:
            ids = (self.tenant, lease["job_id"], lease["lease_epoch"], lease["lease_owner"])
            exists = c.execute(
                """select 1 from job where tenant_id=%s and job_id=%s and lease_epoch=%s and lease_owner=%s
              and state='RUNNING' """
                + " and (job.kind<>'VERIFY' or ("
                + _SCOPE
                + ")) for update",
                ids,
            ).fetchone()
            if not exists:
                return False
            ok = c.execute(
                "update job set "
                + statement
                + """ where tenant_id=%s and job_id=%s and lease_epoch=%s and lease_owner=%s
             and state='RUNNING' and lease_until>clock_timestamp() returning job_id""",
                (*args, *ids),
            ).fetchone()
            if ok and publish:
                publish(c)
            return bool(ok)

    def heartbeat(self, lease, seconds):
        if seconds <= 0:
            raise ValueError("lease")
        return self._update(lease, "lease_until=clock_timestamp()+%s*interval '1 second'", (seconds,))

    def finish(self, lease, publish=None):
        return self._update(lease, "state='DONE',finished_at=clock_timestamp()", (), publish)

    def fail(self, lease, error_code, limit=5):
        return self._update(
            lease,
            """state=case when attempts>=%s then 'FAILED' else 'WAIT' end,
          last_error=%s,available_at=clock_timestamp()+least(300,power(2,least(attempts,8))) * interval '1 second'""",
            (limit, error_code[:64]),
        )

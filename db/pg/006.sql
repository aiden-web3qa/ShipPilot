BEGIN;
SET LOCAL search_path=ship_p1,pg_catalog;
CREATE TABLE service_gate(
 tenant_id text NOT NULL,shop_id text NOT NULL,write_enabled boolean DEFAULT false,
 recycle_enabled boolean DEFAULT false,submission_enabled boolean DEFAULT false,
 read_enabled boolean DEFAULT false,workers_enabled boolean DEFAULT false,
 revision bigint NOT NULL DEFAULT 1,reason text NOT NULL,PRIMARY KEY(tenant_id,shop_id));
CREATE TABLE export_approval(
 tenant_id text NOT NULL,approval_id uuid NOT NULL,shop_id text NOT NULL,
 approved_input text NOT NULL,recipient text NOT NULL,approved_by text NOT NULL,
 valid_until timestamptz NOT NULL,revoked_at timestamptz,PRIMARY KEY(tenant_id,approval_id));
CREATE TABLE access_segment(
 tenant_id text NOT NULL,lease_id uuid NOT NULL,first_byte bigint,last_byte bigint,bytes_sent bigint DEFAULT 0,
 outcome text NOT NULL,PRIMARY KEY(tenant_id,lease_id),FOREIGN KEY(tenant_id,lease_id) REFERENCES read_lease);
CREATE TABLE correction(
 tenant_id text NOT NULL,delivery_id uuid NOT NULL,recipient_ref text NOT NULL,owner_id text NOT NULL,
 due_at timestamptz NOT NULL,notice_ref text,notified_at timestamptz,
 PRIMARY KEY(tenant_id,delivery_id),FOREIGN KEY(tenant_id,delivery_id) REFERENCES delivery);
DO $$ DECLARE n text; BEGIN
 FOREACH n IN ARRAY ARRAY['service_gate','export_approval','access_segment','correction'] LOOP
  EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY',n);
  EXECUTE format('CREATE POLICY tenant_guard ON %I USING(tenant_id=nullif(current_setting(''app.tenant_id'',true),''''))',n);
 END LOOP;
END $$;
GRANT SELECT ON service_gate,export_approval TO ship_api,ship_worker;
GRANT SELECT,UPDATE(stream_seq,published_at) ON outbox TO ship_api;
GRANT SELECT,INSERT,DELETE ON feed_snapshot TO ship_api;
GRANT INSERT ON export_job,access_grant,read_lease,delivery TO ship_api;
GRANT UPDATE(closed_at,expires_at) ON read_lease TO ship_api;
GRANT INSERT,SELECT,UPDATE(outcome,bytes_sent) ON access_segment TO ship_api;
GRANT SELECT,INSERT,UPDATE(notice_ref,notified_at) ON correction TO ship_api;
GRANT SELECT,UPDATE(status,version,zip_sha256,output_ref,expires_at,blocking_reasons) ON export_job TO ship_worker;
GRANT SELECT ON role_scope,assignment TO ship_worker;
GRANT SELECT(state,kind,available_at,attempts) ON job TO ship_api;
CREATE INDEX events_unpublished ON outbox(tenant_id,created_at,event_id) WHERE stream_seq is null;
CREATE INDEX expiry_pages ON feed_snapshot(tenant_id,expires_at);
COMMIT;

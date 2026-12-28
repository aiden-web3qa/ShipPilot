BEGIN;
SET LOCAL search_path=ship_p1,pg_catalog;
CREATE TABLE return_source (
  tenant_id text NOT NULL, actor_id text NOT NULL, platform text NOT NULL, shop_id text NOT NULL, source text NOT NULL,
  allow_result boolean NOT NULL DEFAULT false, PRIMARY KEY(tenant_id,actor_id,platform,shop_id));
CREATE TABLE return_page (
  tenant_id text NOT NULL, cursor_id uuid NOT NULL, scope_hash text NOT NULL, watermark text NOT NULL,
  as_of timestamptz NOT NULL, payload jsonb NOT NULL, PRIMARY KEY(tenant_id,cursor_id));
CREATE INDEX page_ttl ON return_page (tenant_id,as_of);
CREATE INDEX return_queue ON return_case(tenant_id,shop_id,status,deadline_at,return_id);
CREATE INDEX return_allocations ON return_line(tenant_id,order_id,package_line_id);
ALTER TABLE return_source ENABLE ROW LEVEL SECURITY;
ALTER TABLE return_page ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_guard ON return_source USING (tenant_id=nullif(current_setting('app.tenant_id',true),''));
CREATE POLICY tenant_guard ON return_page USING (tenant_id=nullif(current_setting('app.tenant_id',true),''));
GRANT SELECT ON return_source TO ship_api;
GRANT INSERT ON return_line,return_case TO ship_api;
GRANT UPDATE(reserved,consumed,released) ON return_line TO ship_api;
GRANT UPDATE(status,version) ON return_case TO ship_api;
GRANT SELECT,INSERT,DELETE ON return_page TO ship_api;
GRANT SELECT(stream_seq) ON outbox TO ship_api;
COMMIT;

SET LOCAL search_path=ship_p1,pg_catalog;
CREATE TABLE p3_projection (LIKE p2_rel_event INCLUDING DEFAULTS INCLUDING CONSTRAINTS INCLUDING INDEXES);
CREATE INDEX p3_projection_read ON p3_projection(tenant_id,shop_id,dataset,slot,happened_at DESC,event_id);
CREATE TABLE p3_cursor(
 tenant_id text,shop_id text,dataset text,generation bigint NOT NULL,enabled boolean NOT NULL DEFAULT false,
 revision bigint NOT NULL DEFAULT 0, primary key(tenant_id,shop_id,dataset));
CREATE TABLE p3_rollout(
 tenant_id text,shop_id text,actor_id text,idem uuid,body_hash text,response jsonb NOT NULL,at timestamptz default clock_timestamp(),
 primary key(tenant_id,actor_id,idem));
DO $$
DECLARE t text;
BEGIN
 FOREACH t IN ARRAY ARRAY['p3_projection','p3_cursor','p3_rollout'] LOOP
   EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY',t);
   EXECUTE format('CREATE POLICY p3_scope ON %I USING (tenant_id=nullif(current_setting(''app.tenant_id'',true),''''))',t);
 END LOOP;
END $$;
GRANT SELECT,INSERT,UPDATE,DELETE ON p3_projection,p3_cursor TO ship_api;
GRANT SELECT,INSERT ON p3_rollout TO ship_api;
-- A revoked observation must disappear even if the candidate reader is switched off.
ALTER TABLE p3_projection ADD FOREIGN KEY(tenant_id,shop_id,dataset,event_id,slot)
 REFERENCES p2_rel_event ON DELETE CASCADE;

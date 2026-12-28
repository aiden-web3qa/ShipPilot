-- Dedicated database only. Execute once as migration owner after 001.sql.
BEGIN;
SET LOCAL search_path=ship_p1,pg_catalog;
CREATE ROLE ship_api NOLOGIN;
CREATE ROLE ship_worker NOLOGIN;
CREATE ROLE ship_inspector NOLOGIN;
CREATE ROLE ship_anchor NOLOGIN;
CREATE ROLE ship_writer NOLOGIN;
ALTER TABLE station ADD COLUMN required_role text NOT NULL DEFAULT 'PACKER';
ALTER TABLE shift_ticket ADD COLUMN boot_id uuid NOT NULL;
CREATE TABLE order_history(
 tenant_id text NOT NULL, order_id text NOT NULL, version bigint NOT NULL,
 digest text NOT NULL, snapshot jsonb NOT NULL, valid_from timestamptz NOT NULL DEFAULT clock_timestamp(),
 valid_until timestamptz, PRIMARY KEY(tenant_id,order_id,version),
 FOREIGN KEY (tenant_id,order_id) REFERENCES sale_order(tenant_id,order_id));
CREATE UNIQUE INDEX order_current ON order_history(tenant_id,order_id) WHERE valid_until IS NULL;
CREATE TABLE order_review(
 tenant_id text NOT NULL, review_id uuid NOT NULL, source text NOT NULL,event_id text NOT NULL,
 reason text NOT NULL, snapshot jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(tenant_id,review_id));
CREATE TABLE source_scope(
 tenant_id text NOT NULL, actor_id text NOT NULL, source text NOT NULL, platform text NOT NULL, shop_id text NOT NULL,
 PRIMARY KEY (tenant_id,actor_id,source,platform,shop_id));
ALTER TABLE parcel ADD COLUMN active boolean NOT NULL DEFAULT true;
ALTER TABLE parcel_line ADD COLUMN active boolean NOT NULL DEFAULT true;
ALTER TABLE job ADD COLUMN finished_at timestamptz;
CREATE INDEX order_events_lookup ON source_event(tenant_id,source,result_ref);
CREATE INDEX local_shift ON shift_ticket(tenant_id,station_id,actor_id,expires_at DESC);
DO $rls$
DECLARE t text;
BEGIN
 FOREACH t IN ARRAY ARRAY['order_history','order_review','source_scope'] LOOP
  EXECUTE format('ALTER TABLE ship_p1.%I ENABLE ROW LEVEL SECURITY',t);
  EXECUTE format('CREATE POLICY tenant_guard ON ship_p1.%I USING (tenant_id = nullif(current_setting(''app.tenant_id'', true), '''')) WITH CHECK (tenant_id = nullif(current_setting(''app.tenant_id'', true), ''''))',t);
 END LOOP;
END $rls$;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA ship_p1 TO ship_api,ship_worker,ship_inspector,ship_anchor,ship_writer;
GRANT SELECT ON station,role_scope,source_scope,return_case,return_line TO ship_api;
GRANT SELECT,INSERT ON shift_ticket,order_review TO ship_api;
GRANT SELECT,INSERT,UPDATE ON command_log,sale_order,source_event,order_history,parcel,parcel_line TO ship_api;
GRANT INSERT ON outbox,job TO ship_api;
GRANT SELECT(tenant_id,kind,business_key) ON job TO ship_api;
GRANT SELECT,UPDATE ON job TO ship_worker;
GRANT SELECT ON chain_head,audit_log,anchor TO ship_inspector,ship_anchor;
GRANT INSERT ON anchor TO ship_anchor;
GRANT SELECT,INSERT,UPDATE ON chain_head TO ship_writer;
GRANT SELECT,INSERT ON audit_log TO ship_writer;
GRANT USAGE ON SEQUENCE audit_log_log_id_seq TO ship_writer;
-- Only this NOLOGIN role owns append functions. No actor can modify or clear the history.
CREATE FUNCTION audit_prepare() RETURNS TABLE(log_no bigint,seq_no bigint,prior text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,ship_p1,pg_temp AS $$
DECLARE t text:=nullif(current_setting('app.tenant_id',true),'');
BEGIN
 IF t IS NULL THEN RAISE EXCEPTION 'scope missing'; END IF;
 INSERT INTO chain_head VALUES(t,'main',0,repeat('0',64)) ON CONFLICT DO NOTHING;
 RETURN QUERY SELECT nextval('ship_p1.audit_log_log_id_seq'),chain_seq+1,row_hash FROM chain_head WHERE tenant_id=t AND chain_id='main' FOR UPDATE;
END $$;
CREATE FUNCTION audit_append(data bytea,prior text) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,ship_p1,pg_temp AS $$
DECLARE t text:=nullif(current_setting('app.tenant_id',true),'');
 d jsonb:=convert_from(data,'UTF8')::jsonb; h text;
BEGIN
 IF t IS NULL OR d->>'tenant_id' IS DISTINCT FROM t OR d->>'chain_id' IS DISTINCT FROM 'main'
    OR d ? 'row_hash' OR d ? 'prev_hash' THEN RAISE EXCEPTION 'invalid scope'; END IF;
 h:=encode(sha256(convert_to('agri.audit.v1','UTF8')||decode(prior,'hex')||data),'hex');
 UPDATE chain_head SET row_hash=h,chain_seq=chain_seq+1
 WHERE tenant_id=t AND chain_id='main' AND row_hash=prior AND chain_seq=(d->>'chain_seq')::bigint-1;
 IF NOT FOUND THEN RAISE EXCEPTION 'stale head'; END IF;
 INSERT INTO audit_log(tenant_id,log_id,chain_id,chain_seq,action,actor_id,resource_id,request_id,command_id,created_at,canonical_body,prev_hash,row_hash)
 VALUES(t,(d->>'log_id')::bigint,'main',(d->>'chain_seq')::bigint,d->>'action',d->>'actor_id',d->>'resource_id',
 (d->>'request_id')::uuid,(d->>'command_id')::uuid,(d->>'created_at')::timestamptz,data,prior,h);
 RETURN h;
END $$;
GRANT CREATE ON SCHEMA ship_p1 TO ship_writer;
ALTER FUNCTION audit_prepare() OWNER TO ship_writer;
ALTER FUNCTION audit_append(bytea,text) OWNER TO ship_writer;
REVOKE CREATE ON SCHEMA ship_p1 FROM ship_writer;
REVOKE ALL ON FUNCTION audit_prepare(),audit_append(bytea,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION audit_prepare(),audit_append(bytea,text) TO ship_api;
COMMIT;

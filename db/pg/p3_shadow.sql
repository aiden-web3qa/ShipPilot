-- Disposable PostgreSQL cluster. Runtime clients do not inherit ship_shadow.
CREATE ROLE ship_shadow NOLOGIN;
GRANT USAGE ON SCHEMA ship_p1 TO ship_shadow;
CREATE TABLE p3_shadow_gate(
 tenant_id text NOT NULL, shop_id text NOT NULL, revision integer NOT NULL,
 mode text NOT NULL CHECK(mode IN ('SHADOW','RULE')), plan_sha text NOT NULL,
 PRIMARY KEY(tenant_id,shop_id));
CREATE TABLE p3_shadow_pair(
 tenant_id text NOT NULL,shop_id text NOT NULL,eval_id uuid NOT NULL,
 origin_id uuid NOT NULL,return_id text NOT NULL,stage text NOT NULL,cutoff timestamptz NOT NULL,
 input_sha text NOT NULL,profile_id integer NOT NULL,model_digest text,
 payload jsonb NOT NULL CHECK(payload->>'is_shadow_mode'='true'),created_at timestamptz DEFAULT clock_timestamp(),
 PRIMARY KEY (tenant_id,shop_id,eval_id), UNIQUE(tenant_id,shop_id,origin_id),
 UNIQUE(tenant_id,shop_id,return_id,stage,cutoff));
CREATE TABLE p3_shadow_event(
 tenant_id text NOT NULL,shop_id text NOT NULL,seq bigint GENERATED ALWAYS AS IDENTITY,
 topic text NOT NULL CHECK(topic='EVALUATION_ONLY'),resource_id text NOT NULL,
 actor text NOT NULL,action text NOT NULL,created_at timestamptz DEFAULT clock_timestamp(),
 PRIMARY KEY(tenant_id,shop_id,seq));
CREATE TABLE p3_shadow_label(
 tenant_id text NOT NULL,shop_id text NOT NULL,eval_id uuid NOT NULL,revision int NOT NULL,
 label text CHECK(label IN ('NORMAL','LOGISTICS_DAMAGE','SWAP_FRAUD','REFUND_ONLY_ABUSE')),
 platform text NOT NULL,reason text NOT NULL,reference text NOT NULL,actor text NOT NULL,
 effective_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(tenant_id,shop_id,eval_id,revision),
 FOREIGN KEY (tenant_id,shop_id,eval_id) REFERENCES p3_shadow_pair);
CREATE TABLE p3_shadow_command(
 tenant_id text NOT NULL,shop_id text NOT NULL,actor text NOT NULL,idem uuid NOT NULL,
 body_sha text NOT NULL,reply jsonb NOT NULL,PRIMARY KEY(tenant_id,shop_id,actor,idem));
DO $$ DECLARE tbl text;
BEGIN
  FOREACH tbl IN ARRAY ARRAY['p3_shadow_pair','p3_shadow_label','p3_shadow_event','p3_shadow_gate','p3_shadow_command'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY',tbl);
    EXECUTE format('CREATE POLICY private_evaluation ON %I TO ship_shadow USING(tenant_id=nullif(current_setting(''app.tenant_id'',true),'''') and shop_id=''SHOP-A'')',tbl);
    EXECUTE format('GRANT SELECT,INSERT ON %I TO ship_shadow',tbl);
  END LOOP;
END $$;
GRANT UPDATE(mode,revision) ON p3_shadow_gate TO ship_shadow;

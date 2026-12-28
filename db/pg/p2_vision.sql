-- Auxiliary indexes only. A withdrawal removes the online vectors and keeps a tombstone.
SET LOCAL search_path = ship_p1,pg_catalog;
CREATE OR REPLACE FUNCTION p2_unit512(a real[]) RETURNS boolean
LANGUAGE SQL IMMUTABLE STRICT PARALLEL SAFE AS $$
 SELECT array_ndims(a)=1 AND array_lower(a,1)=1 AND cardinality(a)=512 AND
  (SELECT count(v)=512 AND abs(sum(v::float8*v::float8)-1.0)<0.00001 FROM unnest(a) AS e(v))
$$;
CREATE TABLE IF NOT EXISTS p2_vector(
 tenant_id text NOT NULL, shop_id text NOT NULL, source_scope text NOT NULL,
 kind text NOT NULL CHECK(kind in ('shipment','batch','return')),
 sample_id text NOT NULL, source_return text,
 asset_sha text NOT NULL CHECK(length(asset_sha)=64),
 roi_digest text NOT NULL, space_id text NOT NULL,
 sku text NOT NULL,batch_id text NOT NULL,packaging text NOT NULL,
 captured_at timestamptz NOT NULL, available_at timestamptz NOT NULL,
 authorized boolean NOT NULL, quality text, quality_rank double precision NOT NULL,
 meta jsonb NOT NULL, embedding real[] NOT NULL CHECK(p2_unit512(embedding)),
 PRIMARY KEY(tenant_id,shop_id,source_scope,asset_sha,roi_digest,space_id)
);
CREATE INDEX IF NOT EXISTS p2_visual_scope ON p2_vector
 (tenant_id,shop_id,sku,batch_id,space_id,packaging,available_at);
DO $branch$
BEGIN
 IF NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname='vector') AND EXISTS(
    SELECT 1 FROM pg_available_extensions WHERE name='vector') THEN
   EXECUTE 'CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public';
 END IF;
 IF to_regtype('public.vector') IS NOT NULL THEN
   EXECUTE 'ALTER TABLE p2_vector ADD COLUMN IF NOT EXISTS projected public.vector(512) GENERATED ALWAYS AS (embedding::public.vector(512)) STORED';
 END IF;
END $branch$;
CREATE TABLE IF NOT EXISTS p2_sample_withdrawal(
 tenant_id text NOT NULL, shop_id text NOT NULL, batch_id text NOT NULL,
 sample_id text NOT NULL, withdrawn_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(tenant_id,shop_id,batch_id,sample_id)
);
CREATE TABLE IF NOT EXISTS p2_comparison(
 tenant_id text NOT NULL, shop_id text NOT NULL, return_id text NOT NULL,
 comparison_id uuid NOT NULL, version integer NOT NULL CHECK(version>0),
 recorded_at timestamptz NOT NULL, batch_id text NOT NULL,
 space_id text NOT NULL, input_digest text NOT NULL, snapshot jsonb NOT NULL,
 uses_samples text[] NOT NULL, invalidated_at timestamptz,
 PRIMARY KEY(tenant_id,shop_id,return_id,comparison_id)
);
CREATE INDEX IF NOT EXISTS p2_comparison_source ON p2_comparison
 (tenant_id,shop_id,batch_id) WHERE invalidated_at IS NULL;
DO $rls$
DECLARE t text;
BEGIN
 FOREACH t IN ARRAY ARRAY['p2_vector','p2_sample_withdrawal','p2_comparison'] LOOP
   EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY',t);
   IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE schemaname='ship_p1' AND tablename=t AND policyname='p2_vision_scope') THEN
     EXECUTE format('CREATE POLICY p2_vision_scope ON %I USING (tenant_id=nullif(current_setting(''app.tenant_id'',true),''''))',t);
   END IF;
 END LOOP;
END $rls$;
GRANT SELECT,INSERT,DELETE ON p2_vector TO ship_api,ship_worker;
GRANT SELECT,INSERT ON p2_sample_withdrawal TO ship_api;
GRANT SELECT ON p2_sample_withdrawal TO ship_worker;
GRANT SELECT,INSERT ON p2_comparison TO ship_api,ship_worker;
GRANT UPDATE(invalidated_at) ON p2_comparison TO ship_api;


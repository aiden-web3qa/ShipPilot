SET LOCAL search_path=ship_p1,pg_catalog;

CREATE TABLE p3_label_frame(
  tenant_id text NOT NULL,
  shop_id text NOT NULL,
  asset_id text NOT NULL,
  source_version integer NOT NULL CHECK (source_version>=1),
  source_hash text NOT NULL CHECK(length(source_hash)=64),
  original_jpeg bytea NOT NULL,
  transform_id text NOT NULL,
  metadata jsonb NOT NULL,
  authorized boolean NOT NULL,
  revision integer NOT NULL DEFAULT 0 CHECK (revision>=0),
  state text NOT NULL DEFAULT 'OPEN' CHECK (state IN ('OPEN','SECOND','DISPUTED','APPROVED','HELD','WITHDRAWN')),
  PRIMARY KEY(tenant_id,shop_id,asset_id)
);
CREATE TABLE p3_label_edit(
  tenant_id text NOT NULL,shop_id text NOT NULL,asset_id text NOT NULL,
  revision integer NOT NULL CHECK (revision>0), actor_id text NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),annotation jsonb NOT NULL,
  annotation_hash text NOT NULL CHECK(length(annotation_hash)=64),
  PRIMARY KEY(tenant_id,shop_id,asset_id,revision),
  FOREIGN KEY(tenant_id,shop_id,asset_id) REFERENCES p3_label_frame
);
CREATE TABLE p3_label_hints(
  tenant_id text NOT NULL,shop_id text NOT NULL,asset_id text NOT NULL,
  actor_id text NOT NULL,revision integer NOT NULL,
  hints jsonb NOT NULL,hint_id text NOT NULL,
  PRIMARY KEY(tenant_id,shop_id,asset_id,actor_id,revision,hint_id),
  FOREIGN KEY(tenant_id,shop_id,asset_id) REFERENCES p3_label_frame
);
CREATE TABLE p3_label_policy(
  tenant_id text NOT NULL,shop_id text NOT NULL,station text NOT NULL,
  sku text NOT NULL, enabled boolean NOT NULL,revision integer NOT NULL DEFAULT 0,
  PRIMARY KEY(tenant_id,shop_id,station,sku)
);
CREATE TABLE p3_label_dataset(
  tenant_id text NOT NULL,shop_id text NOT NULL,dataset_id uuid NOT NULL,
  dataset_hash text NOT NULL,manifest jsonb NOT NULL,
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY(tenant_id,shop_id,dataset_id)
);
CREATE TABLE p3_label_op(
  tenant_id text NOT NULL,shop_id text NOT NULL,actor_id text NOT NULL,idem uuid NOT NULL,
  request_hash text NOT NULL,response jsonb NOT NULL,
  PRIMARY KEY(tenant_id,shop_id,actor_id,idem)
);
DO $label$
DECLARE n text;
BEGIN
 FOREACH n IN ARRAY ARRAY['p3_label_frame','p3_label_edit','p3_label_hints','p3_label_policy','p3_label_dataset','p3_label_op'] LOOP
  EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY',n);
  EXECUTE format('CREATE POLICY label_scope ON %I USING(tenant_id=nullif(current_setting(''app.tenant_id'', true),'''') AND shop_id=''SHOP-A'')',n);
  EXECUTE format('GRANT SELECT, INSERT ON %I TO ship_api',n);
 END LOOP;
END $label$;
GRANT UPDATE(revision,state,authorized) ON p3_label_frame TO ship_api;
GRANT UPDATE(enabled,revision) ON p3_label_policy TO ship_api;

BEGIN;
SET LOCAL search_path=ship_p1,pg_catalog;
CREATE TABLE p2_task(
 tenant_id text NOT NULL,task_id uuid NOT NULL,return_id text NOT NULL,kind text NOT NULL CHECK(kind IN ('OCR','COMPARE')),
 case_version bigint NOT NULL,round_no int NOT NULL,input_version int NOT NULL,revision int NOT NULL DEFAULT 1,
 actor_id text NOT NULL,idem uuid NOT NULL,body_hash text NOT NULL,source_hash text NOT NULL,source_image bytea NOT NULL,
 source_meta jsonb NOT NULL,model_version text NOT NULL,status text NOT NULL CHECK(status IN('MANUAL','PENDING','READY','AI_TIMEOUT','FAILED','SUPERSEDED')),
 reason text,result jsonb,manual jsonb,accepted_at timestamptz NOT NULL,deadline_at timestamptz,decided_at timestamptz,
 PRIMARY KEY(tenant_id,task_id), UNIQUE(tenant_id,actor_id,idem), UNIQUE(tenant_id,return_id,kind,input_version),
 FOREIGN KEY(tenant_id,return_id) REFERENCES return_case,
 CHECK((status='READY')=(result IS NOT NULL)),CHECK(octet_length(source_image) BETWEEN 1 AND 4194304)
);
CREATE TABLE p2_delivery(
 tenant_id text NOT NULL, task_id uuid NOT NULL,kind text NOT NULL,available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 send_count int NOT NULL DEFAULT 0, PRIMARY KEY(tenant_id,task_id),FOREIGN KEY(tenant_id,task_id) REFERENCES p2_task);
CREATE TABLE p2_attempt(
 tenant_id text NOT NULL, task_id uuid NOT NULL, outcome text NOT NULL, payload jsonb,at_time timestamptz NOT NULL,
 PRIMARY KEY(tenant_id,task_id),FOREIGN KEY(tenant_id,task_id) REFERENCES p2_task);
CREATE TABLE p2_change(
 tenant_id text NOT NULL,return_id text NOT NULL,seq bigint NOT NULL,task_id uuid NOT NULL,revision int NOT NULL,
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(tenant_id,return_id,seq),FOREIGN KEY(tenant_id,task_id) REFERENCES p2_task);
CREATE TABLE p2_op(
 tenant_id text NOT NULL,actor_id text NOT NULL,idem uuid NOT NULL,hash text NOT NULL,
 PRIMARY KEY(tenant_id,actor_id,idem));
CREATE INDEX p2_wait ON p2_task(tenant_id,deadline_at) WHERE status='PENDING';
DO $$ DECLARE n text; BEGIN
 FOREACH n IN ARRAY ARRAY['p2_task','p2_delivery','p2_attempt','p2_change','p2_op'] LOOP
  EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY',n);
  EXECUTE format('CREATE POLICY tenant_guard ON %I USING(tenant_id=nullif(current_setting(''app.tenant_id'',true),''''))',n);
 END LOOP;
END $$;
GRANT SELECT,INSERT ON p2_task,p2_delivery,p2_attempt,p2_change,p2_op TO ship_api;
GRANT UPDATE(status,reason,revision,result,manual,decided_at) ON p2_task TO ship_api;
GRANT UPDATE(available_at,send_count) ON p2_delivery TO ship_api;
COMMIT;

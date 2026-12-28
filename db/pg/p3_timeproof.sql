SET LOCAL search_path=ship_p1,pg_catalog;
CREATE TABLE p3_timeproof (
 tenant_id text NOT NULL,shop_id text NOT NULL,source_id text NOT NULL,
 evidence_id uuid NOT NULL,manifest_version integer NOT NULL,digest text NOT NULL,
 receipt_id uuid NOT NULL,request_id uuid NOT NULL,policy text NOT NULL,query_der bytea NOT NULL,
 state text NOT NULL CHECK(state IN ('QUEUED','TSA_PENDING','VERIFIED_SIMULATION','FAILED')),
 lease uuid,leased_until timestamptz,
 attempts integer NOT NULL DEFAULT 0,actor_id text NOT NULL,
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 response_der bytea,issuer_der bytea,root_der bytea,crl_der bytea,verification jsonb,reason text,
 PRIMARY KEY(tenant_id,shop_id,source_id), UNIQUE(tenant_id,request_id), UNIQUE(tenant_id,evidence_id,manifest_version),
 CHECK((state='VERIFIED_SIMULATION')=(response_der is not null)),
 CHECK(state<>'VERIFIED_SIMULATION' OR (issuer_der IS NOT NULL AND root_der IS NOT NULL AND crl_der IS NOT NULL AND verification IS NOT NULL))
);
CREATE TABLE p3_timeproof_event(
 tenant_id text NOT NULL,shop_id text NOT NULL,source_id text NOT NULL,actor_id text NOT NULL,idem uuid NOT NULL,
 action text NOT NULL,body_hash text NOT NULL,details jsonb NOT NULL,recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(tenant_id,actor_id,idem),
 FOREIGN KEY(tenant_id,shop_id,source_id) REFERENCES p3_timeproof(tenant_id,shop_id,source_id)
);
CREATE INDEX p3_tsa_waiting ON p3_timeproof(tenant_id,shop_id,created_at) WHERE state='QUEUED';
CREATE INDEX p3_tsa_history ON p3_timeproof_event(tenant_id,shop_id,source_id,recorded_at);
ALTER TABLE p3_timeproof ENABLE ROW LEVEL SECURITY;
ALTER TABLE p3_timeproof_event ENABLE ROW LEVEL SECURITY;
CREATE POLICY proof_scope ON p3_timeproof USING (tenant_id=nullif(current_setting('app.tenant_id',true),''));
CREATE POLICY proof_event_scope ON p3_timeproof_event USING (tenant_id=nullif(current_setting('app.tenant_id',true),''));
GRANT SELECT,INSERT ON p3_timeproof,p3_timeproof_event TO ship_api;
GRANT UPDATE(actor_id,lease,leased_until,state,attempts,response_der,issuer_der,root_der,crl_der,verification,reason) ON p3_timeproof TO ship_api;

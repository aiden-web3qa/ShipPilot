BEGIN;
SET LOCAL search_path=ship_p1,pg_catalog;

-- Each synthetic replay set is partitioned by shop and case. No personal plaintext is persisted.
CREATE TABLE p2_rel_scope (
    tenant_id text NOT NULL, shop_id text NOT NULL, dataset text NOT NULL,
    generation bigint NOT NULL DEFAULT 1, key_id int NOT NULL DEFAULT 1,
    loaded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(tenant_id,shop_id,dataset)
);

CREATE TABLE p2_rel_node (
    tenant_id text NOT NULL, shop_id text NOT NULL, dataset text NOT NULL, slot int NOT NULL,
    kind text NOT NULL CHECK (kind IN ('address','phone','device','ip')),
    source_group text NOT NULL CHECK(source_group IN ('form','device','carrier','station')),
    purpose text NOT NULL CHECK(purpose='REVIEW'),
    rule_version text NOT NULL CHECK(rule_version='SIM-N1'),
    confidence text NOT NULL CHECK(confidence IN ('VERIFIED','PUBLIC')),
    PRIMARY KEY(tenant_id,shop_id,dataset,slot),
    FOREIGN KEY(tenant_id,shop_id,dataset) REFERENCES p2_rel_scope
);

-- Key rotation adds a second alias to the same slot, not a second observation.
CREATE TABLE p2_rel_alias (
    tenant_id text NOT NULL, shop_id text NOT NULL, dataset text NOT NULL, slot int NOT NULL,
    key_id int NOT NULL, mac bytea NOT NULL CHECK(octet_length(mac)=32),
    PRIMARY KEY(tenant_id,shop_id,dataset,key_id,slot),
    UNIQUE(tenant_id,shop_id,dataset,key_id,mac),
    FOREIGN KEY(tenant_id,shop_id,dataset,slot) REFERENCES p2_rel_node ON DELETE CASCADE
);

CREATE TABLE p2_rel_event (
    tenant_id text NOT NULL, shop_id text NOT NULL, dataset text NOT NULL, event_id bigint NOT NULL,
    slot int NOT NULL, account_key bigint NOT NULL, order_key bigint NOT NULL,
    event_kind text NOT NULL CHECK (event_kind IN ('signed','claim')),
    happened_at timestamptz NOT NULL, visible_at timestamptz NOT NULL CHECK (visible_at>=happened_at),
    invalidated_at timestamptz CHECK (invalidated_at>=visible_at), source_case text NOT NULL,
    PRIMARY KEY(tenant_id,shop_id,dataset,event_id,slot),
    FOREIGN KEY(tenant_id,shop_id,dataset,slot) REFERENCES p2_rel_node ON DELETE CASCADE
);
CREATE INDEX p2_rel_observations ON p2_rel_event(tenant_id,shop_id,dataset,slot,happened_at DESC,event_id);

-- Tombstones contain no join tokens. A cancellation can arrive before its source event.
CREATE TABLE p2_rel_cancellation (
    tenant_id text NOT NULL, shop_id text NOT NULL, dataset text NOT NULL, event_id bigint NOT NULL,
    invalidated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(tenant_id,shop_id,dataset,event_id),
    FOREIGN KEY(tenant_id,shop_id,dataset) REFERENCES p2_rel_scope
);

-- Correction history retains no raw reason, alias, or contact data.
CREATE TABLE p2_rel_change (
    tenant_id text NOT NULL, shop_id text NOT NULL, dataset text NOT NULL, generation bigint NOT NULL,
    slot int NOT NULL, action text NOT NULL CHECK (action IN ('PUBLIC','WRONG','BATCH','WITHDRAW','ROTATE','RETIRE','REFRESH','CANCEL')),
    reason_hash text NOT NULL, at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(tenant_id,shop_id,dataset,generation),
    FOREIGN KEY(tenant_id,shop_id,dataset) REFERENCES p2_rel_scope
);
CREATE INDEX p2_rel_historical ON p2_rel_change(tenant_id,shop_id,dataset,slot,at DESC);

CREATE INDEX p2_rel_batch ON p2_rel_change(tenant_id,shop_id,dataset,at) WHERE action='BATCH';

-- A daily checkpoint can only be published for an unchanged generation.
CREATE TABLE p2_rel_checkpoint (
    tenant_id text NOT NULL, shop_id text NOT NULL, dataset text NOT NULL,
    generation bigint NOT NULL, as_of timestamptz NOT NULL, counters jsonb NOT NULL,
    PRIMARY KEY(tenant_id,shop_id,dataset), FOREIGN KEY(tenant_id,shop_id,dataset) REFERENCES p2_rel_scope
);

DO $$ DECLARE n text; BEGIN
    FOREACH n IN ARRAY ARRAY['p2_rel_scope','p2_rel_node','p2_rel_alias','p2_rel_event','p2_rel_change','p2_rel_checkpoint','p2_rel_cancellation'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY',n);
        EXECUTE format('CREATE POLICY tenant_guard ON %I USING(tenant_id=nullif(current_setting(''app.tenant_id'',true),''''))',n);
        EXECUTE format('GRANT SELECT,INSERT ON %I TO ship_api',n);
    END LOOP;
END $$;
GRANT UPDATE(generation,key_id,loaded_at) ON p2_rel_scope TO ship_api;
GRANT DELETE ON p2_rel_alias,p2_rel_node,p2_rel_event,p2_rel_checkpoint TO ship_api;
GRANT UPDATE(invalidated_at) ON p2_rel_event TO ship_api;
GRANT UPDATE(generation,as_of,counters) ON p2_rel_checkpoint TO ship_api;
COMMIT;

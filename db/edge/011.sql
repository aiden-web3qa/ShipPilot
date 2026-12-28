-- SQLite 本地约束参考。只用于新建隔离演练库。表对应会话与上传，不是服务端业务迁移。
-- 以下连接设置对每个新连接分别执行。实际运行还要检查返回值、磁盘及驱动行为。
PRAGMA foreign_keys=ON;
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
BEGIN IMMEDIATE;
CREATE TABLE local_session (
    tenant TEXT NOT NULL, session_id TEXT NOT NULL, station TEXT NOT NULL,
    evidence_id TEXT NOT NULL, ticket TEXT NOT NULL, boot_id TEXT NOT NULL,
    controller_epoch INTEGER NOT NULL CHECK(controller_epoch>0),
    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
    state TEXT NOT NULL CHECK(state IN ('STARTING','RECORDING','CLOSING','SEALED','ABORTED','QUARANTINED')),
    PRIMARY KEY(tenant,session_id), UNIQUE(tenant,evidence_id)
);
-- 一台实体工位必须有全局稳定设备号，跨租户切换也不得同时拍摄两个包裹。
CREATE UNIQUE INDEX one_active_station ON local_session(station)
  WHERE state IN ('STARTING','RECORDING','CLOSING');
CREATE TABLE local_command (
    tenant TEXT NOT NULL, command_id TEXT NOT NULL, session_id TEXT NOT NULL,
    operation TEXT NOT NULL, payload_digest TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('RECEIVED','DONE','FAILED')), result_ref TEXT,
    PRIMARY KEY(tenant,command_id),
    FOREIGN KEY(tenant,session_id) REFERENCES local_session(tenant,session_id)
);
CREATE TABLE event_log (
    tenant TEXT NOT NULL, session_id TEXT NOT NULL, seq INTEGER NOT NULL CHECK(seq>0),
    boot_id TEXT NOT NULL, tick_ms INTEGER NOT NULL CHECK(tick_ms>=0), recorded_utc TEXT NOT NULL,
    kind TEXT NOT NULL, body_json TEXT NOT NULL CHECK(json_valid(body_json)),
    PRIMARY KEY(tenant,session_id,seq),
    FOREIGN KEY(tenant,session_id) REFERENCES local_session(tenant,session_id)
);
CREATE TABLE local_asset (
    tenant TEXT NOT NULL, evidence_id TEXT NOT NULL, asset_id TEXT NOT NULL, seq INTEGER NOT NULL CHECK(seq>0),
    rel_path TEXT NOT NULL UNIQUE, file_size INTEGER CHECK(file_size>0),
    sha256 TEXT CHECK(length(sha256)=64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
    state TEXT NOT NULL CHECK(state IN ('EXPECTED','CLOSED','HASHED','QUARANTINED')),
    CHECK(state!='HASHED' OR (file_size IS NOT NULL AND sha256 IS NOT NULL)),
    PRIMARY KEY(tenant,evidence_id,asset_id), UNIQUE(tenant,evidence_id,seq),
    FOREIGN KEY(tenant,evidence_id) REFERENCES local_session(tenant,evidence_id)
);
CREATE TABLE transfer (
    tenant TEXT NOT NULL, evidence_id TEXT NOT NULL, manifest_sha256 TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('HASHED','UPLOADING','VERIFYING','SIGN_PENDING','VERIFIED','QUARANTINED')),
    lease_epoch INTEGER NOT NULL DEFAULT 0 CHECK(lease_epoch>=0), lease_owner TEXT,
    retry_after_utc TEXT, receipt_ref TEXT, bound_version INTEGER,
    frozen INTEGER NOT NULL DEFAULT 0 CHECK(frozen IN(0,1)),
    CHECK(length(manifest_sha256)=64 AND manifest_sha256 NOT GLOB '*[^0-9a-f]*'),
    CHECK(state!='VERIFIED' OR (receipt_ref IS NOT NULL AND length(receipt_ref)>0)),
    PRIMARY KEY(tenant,evidence_id),
    FOREIGN KEY(tenant,evidence_id) REFERENCES local_session(tenant,evidence_id)
);
CREATE TABLE upload_attempt (
    tenant TEXT NOT NULL, evidence_id TEXT NOT NULL, asset_id TEXT NOT NULL, upload_id TEXT NOT NULL,
    lease_epoch INTEGER NOT NULL, stage_path TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL CHECK(state IN ('OPEN','MERGING','STORED','FAILED','EXPIRED')),
    PRIMARY KEY(tenant,upload_id),
    FOREIGN KEY(tenant,evidence_id) REFERENCES transfer(tenant,evidence_id),
    FOREIGN KEY(tenant,evidence_id,asset_id) REFERENCES local_asset(tenant,evidence_id,asset_id)
);
CREATE TABLE saved_part (
    tenant TEXT NOT NULL, upload_id TEXT NOT NULL, part_no INTEGER NOT NULL CHECK(part_no>0),
    offset_bytes INTEGER NOT NULL CHECK(offset_bytes>=0), n_bytes INTEGER NOT NULL CHECK(n_bytes>0),
    etag TEXT NOT NULL, sha256 TEXT NOT NULL CHECK(length(sha256)=64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
    PRIMARY KEY(tenant,upload_id,part_no),
    FOREIGN KEY(tenant,upload_id) REFERENCES upload_attempt(tenant,upload_id)
);
CREATE TABLE cleanup_intent (
    tenant TEXT NOT NULL, evidence_id TEXT NOT NULL, batch TEXT NOT NULL,
    permit_id TEXT NOT NULL, expires_utc TEXT NOT NULL, checked_version INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('STAGED','CANCELLED','CONFIRMED','FINISHED')),
    PRIMARY KEY(tenant,evidence_id,batch),
    FOREIGN KEY(tenant,evidence_id) REFERENCES transfer(tenant,evidence_id)
);
CREATE UNIQUE INDEX one_cleanup ON cleanup_intent(tenant,evidence_id)
    WHERE state IN ('STAGED','CONFIRMED');
-- 这里仅检查本地最后已知状态，不能替代联网复核服务端许可及读取租约。
CREATE TRIGGER guard_cleanup BEFORE INSERT ON cleanup_intent
WHEN NOT EXISTS (SELECT 1 FROM transfer t WHERE t.tenant=NEW.tenant AND t.evidence_id=NEW.evidence_id
  AND t.state='VERIFIED' AND t.bound_version=NEW.checked_version AND t.frozen=0)
BEGIN SELECT RAISE(ABORT,'CLEANUP_NOT_ALLOWED'); END;
CREATE TRIGGER guard_confirmation BEFORE UPDATE OF state ON cleanup_intent
WHEN NEW.state='CONFIRMED' AND NOT EXISTS (SELECT 1 FROM transfer t WHERE t.tenant=NEW.tenant
  AND t.evidence_id=NEW.evidence_id AND t.state='VERIFIED' AND t.bound_version=NEW.checked_version AND t.frozen=0)
BEGIN SELECT RAISE(ABORT,'CLEANUP_CHANGED'); END;
PRAGMA user_version=11;
COMMIT;

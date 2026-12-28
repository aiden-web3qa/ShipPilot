-- 在 base/10-edge.sql 新建的空库上执行一次。已有工位先做备份与升级演练。
PRAGMA foreign_keys=ON;
PRAGMA synchronous=FULL;
BEGIN IMMEDIATE;
-- D08  本机配置、工位版本与控制世代
CREATE TABLE station_state (
  tenant text NOT NULL,
  station TEXT NOT NULL,
  revision INTEGER NOT NULL,
  controller_epoch INTEGER NOT NULL,
  boot_id TEXT NOT NULL,
  config_json TEXT NOT NULL,
  ticket_json TEXT,
  status TEXT NOT NULL,
  PRIMARY KEY (tenant,station)
);

-- D09  先登记未归会话的扫码和指令
CREATE TABLE scan_inbox (
  tenant text NOT NULL,
  scan_id TEXT NOT NULL,
  station TEXT NOT NULL,
  seq INTEGER NOT NULL,
  command_id TEXT NOT NULL,
  digest TEXT NOT NULL,
  state TEXT NOT NULL,
  tick_ms INTEGER NOT NULL,
  payload TEXT NOT NULL,
  session_id TEXT,
  PRIMARY KEY (tenant,scan_id),
  UNIQUE (tenant,station,seq),
  UNIQUE (tenant,command_id),
  FOREIGN KEY (tenant,station) REFERENCES station_state (tenant,station),
  FOREIGN KEY (tenant,session_id) REFERENCES local_session (tenant,session_id)
);

-- D10  按观察序号冻结有效称量读数
CREATE TABLE sample (
  tenant text NOT NULL,
  session_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  window_epoch INTEGER NOT NULL,
  device_seq INTEGER,
  mono_ms INTEGER NOT NULL,
  ts_ms INTEGER NOT NULL,
  weight_mg INTEGER NOT NULL,
  device_stable INTEGER,
  stable INTEGER NOT NULL,
  PRIMARY KEY (tenant,session_id,seq),
  FOREIGN KEY (tenant,session_id) REFERENCES local_session (tenant,session_id),
  CHECK(stable IN (0,1) AND (device_stable IS NULL OR device_stable IN (0,1)))
);

-- D11  锁重版本和分项扣重
CREATE TABLE local_weight (
  tenant text NOT NULL,
  session_id TEXT NOT NULL,
  weight_version INTEGER NOT NULL,
  lock_seq INTEGER,
  invalidated_seq INTEGER,
  gross_mg INTEGER,
  packaging_mg INTEGER,
  ice_mg INTEGER,
  other_mg INTEGER,
  net_mg INTEGER,
  tare_ref TEXT,
  PRIMARY KEY (tenant,session_id,weight_version),
  FOREIGN KEY (tenant,session_id) REFERENCES local_session (tenant,session_id),
  FOREIGN KEY (tenant,session_id,lock_seq) REFERENCES sample (tenant,session_id,seq),
  CHECK(net_mg IS NULL OR (net_mg>=0 AND gross_mg IS NOT NULL AND packaging_mg IS NOT NULL AND ice_mg IS NOT NULL AND other_mg IS NOT NULL AND net_mg=gross_mg-packaging_mg-ice_mg-other_mg))
);

-- D13  每段时基和首帧误差预算
CREATE TABLE segment_clock (
  tenant text NOT NULL,
  evidence_id TEXT NOT NULL,
  asset_id TEXT NOT NULL,
  camera_id TEXT NOT NULL,
  first_pts INTEGER NOT NULL,
  time_num INTEGER NOT NULL,
  time_den INTEGER NOT NULL,
  first_mono_ms INTEGER NOT NULL,
  uncertainty_ms INTEGER NOT NULL,
  PRIMARY KEY (tenant,evidence_id,asset_id),
  FOREIGN KEY (tenant,evidence_id,asset_id) REFERENCES local_asset (tenant,evidence_id,asset_id),
  CHECK(time_num>0 AND time_den>0 AND uncertainty_ms>=0)
);

-- D14  封存后的原始规范字节
CREATE TABLE sealed_manifest (
  tenant text NOT NULL,
  evidence_id TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  body BLOB NOT NULL,
  binding_json TEXT NOT NULL,
  sealed_utc TEXT NOT NULL,
  PRIMARY KEY (tenant,evidence_id),
  FOREIGN KEY (tenant,evidence_id) REFERENCES local_session (tenant,evidence_id)
);

-- D15  待传作业的时限与重启标识
CREATE TABLE transfer_lease (
  tenant text NOT NULL,
  evidence_id TEXT NOT NULL,
  lease_until_utc TEXT NOT NULL,
  boot_id TEXT NOT NULL,
  tick_until INTEGER NOT NULL,
  PRIMARY KEY (tenant,evidence_id),
  FOREIGN KEY (tenant,evidence_id) REFERENCES transfer (tenant,evidence_id)
);

-- D19  回收批次的文件移动清单和在线确认
CREATE TABLE local_hold (
  tenant text NOT NULL,
  evidence_id TEXT NOT NULL,
  batch TEXT NOT NULL,
  move_list TEXT NOT NULL,
  permit_body TEXT NOT NULL,
  updated_utc TEXT NOT NULL,
  PRIMARY KEY (tenant,evidence_id,batch),
  FOREIGN KEY (tenant,evidence_id,batch) REFERENCES cleanup_intent (tenant,evidence_id,batch)
);
CREATE UNIQUE INDEX current_lock ON local_weight(tenant,session_id) WHERE invalidated_seq IS NULL;
CREATE INDEX pending_scans ON scan_inbox(tenant,station,state,seq);
CREATE UNIQUE INDEX device_serial_unique ON sample(tenant,session_id,window_epoch,device_seq) WHERE device_seq IS NOT NULL;
CREATE INDEX diagnostic_range ON event_log(tenant,session_id,tick_ms);
CREATE TRIGGER no_active_delete BEFORE DELETE ON local_asset
 WHEN NOT EXISTS(SELECT 1 FROM cleanup_intent i JOIN transfer t USING(tenant,evidence_id)
 WHERE i.tenant=OLD.tenant AND i.evidence_id=OLD.evidence_id AND i.state='CONFIRMED'
 AND t.state='VERIFIED' AND t.frozen=0 AND t.bound_version=i.checked_version)
 BEGIN SELECT RAISE(ABORT,'PRESERVE_ASSET_ROW'); END;
PRAGMA user_version=12;
COMMIT;

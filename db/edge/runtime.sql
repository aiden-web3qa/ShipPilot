-- Idempotent D08-D12 local additions, based on the handbook's user_version 12.
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS device_check (
 station TEXT NOT NULL, checked_at TEXT NOT NULL, boot TEXT NOT NULL, details TEXT NOT NULL, last_good TEXT);
CREATE TABLE IF NOT EXISTS local_result (
 tenant TEXT NOT NULL, command_id TEXT NOT NULL, digest TEXT NOT NULL, result TEXT NOT NULL,
 PRIMARY KEY(tenant,command_id));
CREATE TABLE IF NOT EXISTS session_meta (
 tenant TEXT NOT NULL,session_id TEXT NOT NULL,data TEXT NOT NULL CHECK(json_valid(data)),
 PRIMARY KEY(tenant,session_id), FOREIGN KEY(tenant,session_id) REFERENCES local_session);
CREATE TABLE IF NOT EXISTS raw_scale (
 tenant TEXT NOT NULL,session_id TEXT NOT NULL, frame_no INTEGER NOT NULL,raw_hex TEXT NOT NULL,
 mono_ms INTEGER NOT NULL, sample_seq INTEGER, outcome TEXT NOT NULL, purpose TEXT NOT NULL,
 PRIMARY KEY(tenant,session_id,frame_no), FOREIGN KEY(tenant,session_id) REFERENCES local_session);
CREATE TABLE IF NOT EXISTS tare_record (
 tenant TEXT NOT NULL,session_id TEXT NOT NULL, ref TEXT NOT NULL, operator TEXT NOT NULL, at TEXT NOT NULL,
 details TEXT NOT NULL, PRIMARY KEY(tenant,session_id,ref),FOREIGN KEY(tenant,session_id) REFERENCES local_session);
CREATE TABLE IF NOT EXISTS incident (
 id TEXT PRIMARY KEY,station TEXT NOT NULL,operator TEXT NOT NULL,at TEXT NOT NULL,issues TEXT NOT NULL);
COMMIT;

-- Explicit OceanBase/MySQL migration for the verified xunjia_* schema only.
-- Executable, idempotent entrypoint: server.negotiation.schema.migrate_review_schema
-- (called by deploy/physical_thread_migration.py after the 006 index check).
-- It inspects by default; apply=True runs only the missing steps below, then
-- re-inspects. A same-name index with different columns fails with
-- REVIEW_INDEX_INCOMPATIBLE:<name>; nothing is rewritten and no row is read,
-- changed or deleted. Hold the deployment DDL lock and capture
-- SHOW CREATE TABLE / SHOW INDEX of the affected tables first.
--
-- Inspection (repeat for each index name below):
--   SELECT COLUMN_NAME, NON_UNIQUE, SEQ_IN_INDEX, SUB_PART FROM INFORMATION_SCHEMA.STATISTICS
--   WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='<table>' AND INDEX_NAME='<name>' ORDER BY SEQ_IN_INDEX;

CREATE TABLE IF NOT EXISTS xj2_inbound_quarantine (
        quarantine_id VARCHAR(64) PRIMARY KEY, owner_id VARCHAR(160) NOT NULL,
        workbench_id VARCHAR(160), account_uid VARCHAR(80), peer_uid VARCHAR(160),
        target_event_id VARCHAR(160), state VARCHAR(24) NOT NULL, reason VARCHAR(160) NOT NULL,
        envelope_hash VARCHAR(64) NOT NULL, envelope_json LONGTEXT NOT NULL,
        attempts BIGINT NOT NULL, created_at DOUBLE NOT NULL, updated_at DOUBLE NOT NULL,
        UNIQUE(owner_id,envelope_hash), KEY idx_xj2_quarantine_owner (owner_id,state,created_at), KEY idx_xj2_quarantine_target (owner_id,peer_uid,target_event_id)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

-- Execute each only when its inspection returned zero rows:
-- CREATE INDEX idx_xj2_message_target ON xj2_message (target_id);
-- CREATE INDEX idx_xj2_audit_entity ON xj2_audit (owner_id,kind,entity_id);
-- CREATE INDEX idx_xj2_cmd_expiry ON xj2_command (state,expires_at);
-- CREATE INDEX idx_xj2_reset_state ON xj2_session_reset (state,created_at);

-- Redundant/unused secondary indexes. Drop only when the inspection shows
-- exactly these ordered columns (member_id,side,revision) / (state,lease_until):
-- DROP INDEX idx_xj2_quote_current ON xj2_quote;
-- DROP INDEX idx_xj2_reply_job ON xj2_reply_job;

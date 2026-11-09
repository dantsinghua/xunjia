-- Explicit OceanBase/MySQL migration for the verified xunjia_* schema only.
-- Deployment uses server.negotiation.schema.migrate_physical_thread_index:
-- inspect by default; apply=True creates a missing index then revalidates.
-- Repeat apply skips a compatible index. A same-name incompatible index fails
-- with PHYSICAL_THREAD_INDEX_INCOMPATIBLE, without DROP or data modification.
-- Hold the deployment DDL lock and capture SHOW CREATE TABLE / SHOW INDEX first.
SELECT COLUMN_NAME, NON_UNIQUE, SEQ_IN_INDEX, SUB_PART
FROM INFORMATION_SCHEMA.STATISTICS
WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='xj2_thread'
  AND INDEX_NAME='idx_xj2_thread_physical'
ORDER BY SEQ_IN_INDEX;

-- Compatible: exactly account_uid/peer_uid at positions 1/2, NON_UNIQUE=1,
-- SUB_PART IS NULL. Execute only when the inspection returned zero rows:
-- CREATE INDEX idx_xj2_thread_physical ON xj2_thread (account_uid,peer_uid);
-- The checked Python migration is the executable/idempotent entrypoint.

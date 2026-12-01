-- Idempotent index migration for an existing qb_live_best_quote table.
-- schema_qb_live.sql declares these indexes for new installations; CREATE TABLE
-- IF NOT EXISTS never changes an existing table. Each statement adds its index
-- only when information_schema shows it missing, so re-running is harmless.
-- idx_update_time serves qb_live_best_quote_latest (update_time >= today);
-- idx_bond_cnbd_time serves the per-bond dated ChinaBond valuation history.
SET @ddl = (SELECT IF(COUNT(*) = 0,
    'ALTER TABLE qb_live_best_quote ADD KEY idx_update_time (update_time)', 'DO 0')
    FROM information_schema.statistics
    WHERE table_schema = DATABASE() AND table_name = 'qb_live_best_quote' AND index_name = 'idx_update_time');
PREPARE migrate_qb_live_index FROM @ddl;
EXECUTE migrate_qb_live_index;
DEALLOCATE PREPARE migrate_qb_live_index;

SET @ddl = (SELECT IF(COUNT(*) = 0,
    'ALTER TABLE qb_live_best_quote ADD KEY idx_bond_cnbd_time (bond_uni_code, cnbd_date, update_time)', 'DO 0')
    FROM information_schema.statistics
    WHERE table_schema = DATABASE() AND table_name = 'qb_live_best_quote' AND index_name = 'idx_bond_cnbd_time');
PREPARE migrate_qb_live_index FROM @ddl;
EXECUTE migrate_qb_live_index;
DEALLOCATE PREPARE migrate_qb_live_index;

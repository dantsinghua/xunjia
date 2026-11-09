"""Fresh replacement schema. NOT added to the legacy startup/migration path.

All financial values are decimal strings; JSON columns keep field-level
evidence. The application explicitly initializes this schema only when
composing the new business service (tests or approved cutover).
"""
TABLES = ("xj2_owner", "xj2_group", "xj2_thread", "xj2_peer", "xj2_message",
          "xj2_scope", "xj2_quote", "xj2_analysis", "xj2_command", "xj2_decision",
          "xj2_binding", "xj2_batch", "xj2_audit", "xj2_command_member", "xj2_reply_job", "xj2_session_reset")


def migrate_physical_thread_index(tx, *, apply=False):
    """Explicit deployment-only migration; callers own DB scope and DDL locks.

    The default only inspects. An incompatible same-name index is never
    dropped or rewritten. Application startup does not call this function.
    """
    name = 'idx_xj2_thread_physical'
    columns = ['account_uid', 'peer_uid']
    if tx.mysql:
        rows = tx.execute('SELECT COLUMN_NAME,NON_UNIQUE,SEQ_IN_INDEX,SUB_PART '
                          'FROM INFORMATION_SCHEMA.STATISTICS WHERE TABLE_SCHEMA=DATABASE() '
                          'AND TABLE_NAME=? AND INDEX_NAME=? ORDER BY SEQ_IN_INDEX',
                          ('xj2_thread', name)).fetchall()
        compatible = ([row['COLUMN_NAME'] for row in rows] == columns
                      and [int(row['SEQ_IN_INDEX']) for row in rows] == [1, 2]
                      and all(int(row['NON_UNIQUE']) == 1 and row['SUB_PART'] is None for row in rows))
    else:
        rows = [row for row in tx.execute('PRAGMA index_list(xj2_thread)').fetchall() if row['name'] == name]
        compatible = (len(rows) == 1 and not rows[0]['unique'] and not rows[0]['partial']
                      and [row['name'] for row in tx.execute('PRAGMA index_info('+name+')').fetchall()] == columns)
    if rows:
        if not compatible:
            raise ValueError('PHYSICAL_THREAD_INDEX_INCOMPATIBLE')
        return {'ready': True, 'changed': False}
    if not apply:
        return {'ready': False, 'changed': False}
    tx.execute('CREATE INDEX '+name+' ON xj2_thread (account_uid,peer_uid)')
    checked = migrate_physical_thread_index(tx)
    if not checked['ready']:
        raise ValueError('PHYSICAL_THREAD_INDEX_NOT_READY')
    return {'ready': True, 'changed': True}


def statements(mysql: bool = False) -> list[str]:
    text = "LONGTEXT" if mysql else "TEXT"
    plan_default = "" if mysql else " DEFAULT '{}'"
    ddl = [
        """CREATE TABLE IF NOT EXISTS xj2_owner (
        owner_id VARCHAR(160) PRIMARY KEY, control_version BIGINT NOT NULL,
        send_allowed INTEGER NOT NULL, projection_version BIGINT NOT NULL DEFAULT 0)""",
        f"""CREATE TABLE IF NOT EXISTS xj2_group (
        group_id VARCHAR(64) PRIMARY KEY, owner_id VARCHAR(160) NOT NULL,
        bond_code VARCHAR(32) NOT NULL, our_side VARCHAR(8) NOT NULL,
        target_volume VARCHAR(48) NOT NULL, trade_day VARCHAR(10) NOT NULL,
        policy_json {text} NOT NULL, boundary_json {text} NOT NULL,
        valuation_json {text} NOT NULL, version BIGINT NOT NULL,
        policy_version BIGINT NOT NULL, control_version BIGINT NOT NULL,
        send_allowed INTEGER NOT NULL, state VARCHAR(32) NOT NULL,
        review_needed INTEGER NOT NULL, handoff_json {text} NOT NULL,
        plan_json {text} NOT NULL{plan_default}, archived INTEGER NOT NULL DEFAULT 0,
        created_at DOUBLE NOT NULL DEFAULT 0)""",
        """CREATE TABLE IF NOT EXISTS xj2_thread (
        thread_id VARCHAR(64) PRIMARY KEY, owner_id VARCHAR(160) NOT NULL,
        workbench_id VARCHAR(160), account_uid VARCHAR(80) NOT NULL, peer_uid VARCHAR(160) NOT NULL,
        ingest_revision BIGINT NOT NULL, analyzed_revision BIGINT NOT NULL,
        pending_since DOUBLE, last_ingest_at DOUBLE,
        source_watermark BIGINT NOT NULL DEFAULT 0, dispatch_version BIGINT NOT NULL DEFAULT 0,
        receiver_fence_id VARCHAR(160), receiver_fence_version BIGINT NOT NULL DEFAULT 0,
        UNIQUE(owner_id,workbench_id,account_uid,peer_uid))""",
        f"""CREATE TABLE IF NOT EXISTS xj2_peer (
        member_id VARCHAR(64) PRIMARY KEY, group_id VARCHAR(64) NOT NULL,
        thread_id VARCHAR(64) NOT NULL, version BIGINT NOT NULL,
        control_version BIGINT NOT NULL, send_allowed INTEGER NOT NULL,
        pending_command_id VARCHAR(64), waiting_command_id VARCHAR(64),
        waiting_since DOUBLE, response_state VARCHAR(24) NOT NULL,
        reconfirm_day VARCHAR(10), reconfirm_command_id VARCHAR(64),
        our_quote_json {text} NOT NULL, UNIQUE(group_id,thread_id))""",
        f"""CREATE TABLE IF NOT EXISTS xj2_message (
        message_id VARCHAR(64) PRIMARY KEY, thread_id VARCHAR(64) NOT NULL,
        event_id VARCHAR(160) NOT NULL, content_hash VARCHAR(64) NOT NULL,
        source_seq BIGINT NOT NULL, ingest_revision BIGINT NOT NULL,
        direction VARCHAR(8) NOT NULL, kind VARCHAR(16) NOT NULL,
        text {text} NOT NULL, native_id VARCHAR(160), target_id VARCHAR(64),
        occurred_at DOUBLE NOT NULL, received_at DOUBLE NOT NULL,
        trade_day VARCHAR(10) NOT NULL,
        historical INTEGER NOT NULL, reply_json {text}, UNIQUE(thread_id,event_id),
        UNIQUE(thread_id,ingest_revision))""",
        """CREATE TABLE IF NOT EXISTS xj2_scope (
        message_id VARCHAR(64) NOT NULL, member_id VARCHAR(64) NOT NULL,
        relation VARCHAR(24) NOT NULL, PRIMARY KEY(message_id,member_id))""",
        f"""CREATE TABLE IF NOT EXISTS xj2_quote (
        quote_id VARCHAR(64) PRIMARY KEY, member_id VARCHAR(64) NOT NULL,
        side VARCHAR(8) NOT NULL, revision BIGINT NOT NULL,
        analysis_id VARCHAR(64) NOT NULL, state_json {text} NOT NULL,
        created_at DOUBLE NOT NULL, UNIQUE(member_id,side,revision))""",
        f"""CREATE TABLE IF NOT EXISTS xj2_analysis (
        analysis_id VARCHAR(64) PRIMARY KEY, thread_id VARCHAR(64) NOT NULL,
        from_revision BIGINT NOT NULL, through_revision BIGINT NOT NULL,
        state VARCHAR(24) NOT NULL, lease_token VARCHAR(64) NOT NULL,
        lease_until DOUBLE NOT NULL, attempts BIGINT NOT NULL,
        snapshot_json {text} NOT NULL, result_json {text} NOT NULL,
        created_at DOUBLE NOT NULL, committed_at DOUBLE,
        UNIQUE(thread_id,through_revision))""",
        f"""CREATE TABLE IF NOT EXISTS xj2_command (
        command_id VARCHAR(64) PRIMARY KEY, request_id VARCHAR(160) NOT NULL,
        member_id VARCHAR(64) NOT NULL, group_id VARCHAR(64) NOT NULL,
        thread_id VARCHAR(64) NOT NULL, state VARCHAR(24) NOT NULL,
        content_hash VARCHAR(64) NOT NULL, body_json {text} NOT NULL,
        basis_json {text} NOT NULL, result_json {text} NOT NULL,
        cancel_requested INTEGER NOT NULL, sent_at DOUBLE, native_id VARCHAR(160),
        created_at DOUBLE NOT NULL, expires_at DOUBLE NOT NULL,
        account_epoch BIGINT NOT NULL DEFAULT 0,
        UNIQUE(member_id,request_id))""",
        f"""CREATE TABLE IF NOT EXISTS xj2_decision (
        decision_id VARCHAR(64) PRIMARY KEY, member_id VARCHAR(64) NOT NULL,
        basis_json {text} NOT NULL, state VARCHAR(24) NOT NULL,
        result_json {text} NOT NULL, created_at DOUBLE NOT NULL,
        command_id VARCHAR(64))""",
        f"""CREATE TABLE IF NOT EXISTS xj2_binding (
        owner_id VARCHAR(160) PRIMARY KEY, account_uid VARCHAR(80) NOT NULL UNIQUE,
        workbench_id VARCHAR(160) NOT NULL, transport VARCHAR(8) NOT NULL,
        version BIGINT NOT NULL, config_json {text} NOT NULL)""",
        f"""CREATE TABLE IF NOT EXISTS xj2_batch (
        batch_id VARCHAR(64) PRIMARY KEY, owner_id VARCHAR(160) NOT NULL,
        request_id VARCHAR(160) NOT NULL, content_hash VARCHAR(64) NOT NULL,
        version BIGINT NOT NULL, state VARCHAR(24) NOT NULL, binding_version BIGINT NOT NULL,
        preview_json {text} NOT NULL, result_json {text} NOT NULL,
        created_at DOUBLE NOT NULL, UNIQUE(owner_id,request_id))""",
        f"""CREATE TABLE IF NOT EXISTS xj2_audit (
        audit_id VARCHAR(64) PRIMARY KEY, owner_id VARCHAR(160) NOT NULL,
        kind VARCHAR(64) NOT NULL, entity_id VARCHAR(160) NOT NULL,
        created_at DOUBLE NOT NULL, data_json {text} NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS xj2_command_member (
        command_id VARCHAR(64) NOT NULL, member_id VARCHAR(64) NOT NULL,
        PRIMARY KEY(command_id,member_id))""",
        f"""CREATE TABLE IF NOT EXISTS xj2_reply_job (
        job_id VARCHAR(64) PRIMARY KEY, member_id VARCHAR(64) NOT NULL,
        request_id VARCHAR(160) NOT NULL, basis_json {text} NOT NULL,
        state VARCHAR(24) NOT NULL, lease_token VARCHAR(64) NOT NULL,
        lease_until DOUBLE NOT NULL, attempts BIGINT NOT NULL,
        result_json {text} NOT NULL, created_at DOUBLE NOT NULL,
        UNIQUE(member_id,request_id))""",
        f"""CREATE TABLE IF NOT EXISTS xj2_session_reset (
        reset_id VARCHAR(64) PRIMARY KEY, owner_id VARCHAR(160) NOT NULL,
        workbench_id VARCHAR(160) NOT NULL, account_uid VARCHAR(80) NOT NULL,
        binding_version BIGINT NOT NULL, request_id VARCHAR(160) NOT NULL,
        request_hash VARCHAR(64) NOT NULL, account_epoch BIGINT NOT NULL,
        state VARCHAR(24) NOT NULL, code VARCHAR(160) NOT NULL,
        request_json {text} NOT NULL, snapshot_hash VARCHAR(64) NOT NULL,
        snapshot_json {text} NOT NULL, local_cut_json {text} NOT NULL,
        created_at DOUBLE NOT NULL, updated_at DOUBLE NOT NULL,
        UNIQUE(owner_id,request_id), UNIQUE(owner_id,workbench_id,account_uid,account_epoch))""",
    ]
    indexes = [
        ("xj2_thread", "idx_xj2_thread_physical", "account_uid,peer_uid"),
        ("xj2_session_reset", "idx_xj2_reset_scope", "owner_id,account_uid,state"),
        ("xj2_group", "idx_xj2_owner", "owner_id,bond_code"),
        ("xj2_peer", "idx_xj2_peer_thread", "thread_id,group_id"),
        ("xj2_message", "idx_xj2_message_order", "thread_id,source_seq,message_id"),
        ("xj2_scope", "idx_xj2_scope_member", "member_id,message_id"),
        ("xj2_quote", "idx_xj2_quote_current", "member_id,side,revision"),
        ("xj2_analysis", "idx_xj2_analysis_work", "thread_id,state,lease_until"),
        ("xj2_command", "idx_xj2_cmd_pending", "thread_id,state,created_at"),
        ("xj2_command", "idx_xj2_cmd_group", "group_id,state"),
        ("xj2_decision", "idx_xj2_decision_member", "member_id,created_at"),
        ("xj2_batch", "idx_xj2_batch_owner", "owner_id,created_at"),
        ("xj2_audit", "idx_xj2_audit_owner", "owner_id,created_at"),
        ("xj2_command_member", "idx_xj2_command_member", "member_id,command_id"),
        ("xj2_reply_job", "idx_xj2_reply_job", "state,lease_until"),
    ]
    if not mysql:
        return ddl + [f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({cols})"
                      for table, name, cols in indexes]
    result = []
    for table, sql in zip(TABLES, ddl):
        keys = [f"KEY {name} ({cols})" for target, name, cols in indexes if target == table]
        if keys:
            sql = sql[:-1] + ", " + ", ".join(keys) + ")"
        result.append(sql + " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin")
    return result

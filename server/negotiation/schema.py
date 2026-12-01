"""Authoritative V2.2 business schema: tables, secondary indexes and upgrades.

All financial values are decimal strings; JSON columns keep field-level
evidence. Store.initialize creates a fresh schema; existing OceanBase
databases are upgraded only by the explicit migrations below.
"""
TABLES = ("xj2_owner", "xj2_group", "xj2_thread", "xj2_peer", "xj2_message",
          "xj2_scope", "xj2_quote", "xj2_analysis", "xj2_command", "xj2_decision",
          "xj2_binding", "xj2_batch", "xj2_audit", "xj2_command_member", "xj2_reply_job", "xj2_session_reset",
          "xj2_inbound_quarantine")
# Added by the 007 review migration; definitions live in `indexes` below.
REVIEW_INDEX_NAMES = ("idx_xj2_message_target", "idx_xj2_audit_entity", "idx_xj2_cmd_expiry",
                      "idx_xj2_reset_state", "idx_xj2_quarantine_owner", "idx_xj2_quarantine_target")
# Redundant with UNIQUE(member_id,side,revision) / unused by any query.
RETIRED_INDEXES = (("xj2_quote", "idx_xj2_quote_current"), ("xj2_reply_job", "idx_xj2_reply_job"))

def _index_columns(tx, table, name):
    """Ordered columns of a plain non-unique full-column index, [] if absent, None if incompatible."""
    if tx.mysql:
        rows = tx.execute('SELECT COLUMN_NAME,NON_UNIQUE,SEQ_IN_INDEX,SUB_PART '
                          'FROM INFORMATION_SCHEMA.STATISTICS WHERE TABLE_SCHEMA=DATABASE() '
                          'AND TABLE_NAME=? AND INDEX_NAME=? ORDER BY SEQ_IN_INDEX',
                          (table, name)).fetchall()
        if not rows:
            return []
        if (any(int(row['NON_UNIQUE']) != 1 or row['SUB_PART'] is not None for row in rows)
                or [int(row['SEQ_IN_INDEX']) for row in rows] != list(range(1, len(rows) + 1))):
            return None
        return [row['COLUMN_NAME'] for row in rows]
    rows = [row for row in tx.execute('PRAGMA index_list(' + table + ')').fetchall() if row['name'] == name]
    if not rows:
        return []
    if len(rows) != 1 or rows[0]['unique'] or rows[0]['partial']:
        return None
    return [row['name'] for row in tx.execute('PRAGMA index_info(' + name + ')').fetchall()]


def _table_exists(tx, table):
    if tx.mysql:
        return bool(tx.execute('SELECT 1 FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=?',
                               (table,)).fetchall())
    return bool(tx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchall())


def migrate_physical_thread_index(tx, *, apply=False):
    """Explicit deployment-only migration; callers own DB scope and DDL locks.

    The default only inspects. An incompatible same-name index is never
    dropped or rewritten. Application startup does not call this function.
    """
    name = 'idx_xj2_thread_physical'
    columns = _index_columns(tx, 'xj2_thread', name)
    if columns:
        if columns != ['account_uid', 'peer_uid']:
            raise ValueError('PHYSICAL_THREAD_INDEX_INCOMPATIBLE')
        return {'ready': True, 'changed': False}
    if columns is None:
        raise ValueError('PHYSICAL_THREAD_INDEX_INCOMPATIBLE')
    if not apply:
        return {'ready': False, 'changed': False}
    tx.execute('CREATE INDEX '+name+' ON xj2_thread (account_uid,peer_uid)')
    checked = migrate_physical_thread_index(tx)
    if not checked['ready']:
        raise ValueError('PHYSICAL_THREAD_INDEX_NOT_READY')
    return {'ready': True, 'changed': True}


_RETIRED_COLUMNS = {"idx_xj2_quote_current": ["member_id", "side", "revision"],
                    "idx_xj2_reply_job": ["state", "lease_until"]}


def review_indexes():
    return tuple(entry for entry in statements(index_definitions=True) if entry[1] in REVIEW_INDEX_NAMES)


def verify_quarantine_table(tx):
    """A table with the expected secondary indexes can still lose, truncate or duplicate evidence."""
    name='xj2_inbound_quarantine'
    fields={}
    # Read the authoritative CREATE definition; deployment and SQLite use the same field contract.
    for field in tables(tx.mysql)[name].split('(',1)[1].split('UNIQUE(')[0].split(','):
        words=field.strip().upper().split()
        if words:fields[words[0].lower()]=(words[1], 'NOT NULL' in ' '.join(words))
    if tx.mysql:
        rows=tx.execute('SELECT COLUMN_NAME,DATA_TYPE,CHARACTER_MAXIMUM_LENGTH,IS_NULLABLE '
                        'FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=?',(name,)).fetchall()
        columns={row['COLUMN_NAME']:(row['DATA_TYPE'].upper() + ('('+str(row['CHARACTER_MAXIMUM_LENGTH'])+')'
                 if row['DATA_TYPE'].lower()=='varchar' else ''),row['IS_NULLABLE']=='NO') for row in rows}
        rows=tx.execute('SELECT INDEX_NAME,COLUMN_NAME,SUB_PART FROM INFORMATION_SCHEMA.STATISTICS '
                        'WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=? AND NON_UNIQUE=0 ORDER BY INDEX_NAME,SEQ_IN_INDEX',(name,)).fetchall()
        keys={}
        for row in rows:keys.setdefault(row['INDEX_NAME'],[]).append(row['COLUMN_NAME'] if row['SUB_PART'] is None else None)
        primary=keys.pop('PRIMARY',[])
        unique=list(keys.values())
    else:
        rows=tx.execute('PRAGMA table_info(xj2_inbound_quarantine)').fetchall()
        columns={row['name']:(row['type'].upper(),bool(row['notnull'])) for row in rows}
        primary=[row['name'] for row in sorted(rows,key=lambda row:row['pk']) if row['pk']]
        unique=[]
        for row in tx.execute('PRAGMA index_list(xj2_inbound_quarantine)').fetchall():
            if row['unique'] and not row['partial']:
                unique.append([c['name'] for c in tx.execute('SELECT name FROM pragma_index_info(?) ORDER BY seqno',(row['name'],)).fetchall()])
    incompatible=any(k not in columns or columns[k][0]!=typ or (required and not columns[k][1])
                     for k,(typ,required) in fields.items())
    if incompatible or primary!=['quarantine_id'] or ['owner_id','envelope_hash'] not in unique:
        raise ValueError('REVIEW_QUARANTINE_TABLE_INCOMPATIBLE')


def migrate_review_schema(tx, *, apply=False):
    """Idempotent 007 upgrade: quarantine table, review indexes, retired redundant indexes.

    Inspection is the default. A same-name index with other columns is never
    rewritten; apply re-inspects after DDL. No row is read, changed or deleted.
    """
    pending = []
    if not _table_exists(tx, 'xj2_inbound_quarantine'):
        pending.append(('table', 'xj2_inbound_quarantine'))
    else:
        verify_quarantine_table(tx)
    for table, name, cols in review_indexes():
        if table == 'xj2_inbound_quarantine' and pending and pending[0][1] == table:
            continue  # Created inline with its table.
        columns = _index_columns(tx, table, name)
        if columns is None or columns and columns != cols.split(','):
            raise ValueError('REVIEW_INDEX_INCOMPATIBLE:' + name)
        if not columns:
            pending.append(('index', name))
    for table, name in RETIRED_INDEXES:
        columns = _index_columns(tx, table, name)
        if columns:
            if columns != _RETIRED_COLUMNS[name]:
                raise ValueError('REVIEW_INDEX_INCOMPATIBLE:' + name)
            pending.append(('drop', name))
    if not pending or not apply:
        return {'ready': not pending, 'changed': False, 'pending': [name for _kind, name in pending]}
    definitions = {name: (table, cols) for table, name, cols in review_indexes()}
    retired = dict((name, table) for table, name in RETIRED_INDEXES)
    for kind, name in pending:
        if kind == 'table':
            tx.execute(statements(tx.mysql)[TABLES.index(name)] if tx.mysql else tables(False)[name])
            if not tx.mysql:
                for table, index, cols in review_indexes():
                    if table == name:
                        tx.execute(f'CREATE INDEX {index} ON {table} ({cols})')
        elif kind == 'index':
            table, cols = definitions[name]
            tx.execute(f'CREATE INDEX {name} ON {table} ({cols})')
        else:
            tx.execute(f'DROP INDEX {name} ON {retired[name]}' if tx.mysql else f'DROP INDEX {name}')
    checked = migrate_review_schema(tx)
    if not checked['ready']:
        raise ValueError('REVIEW_SCHEMA_NOT_READY')
    return {'ready': True, 'changed': True, 'pending': []}


def tables(mysql: bool = False) -> dict[str, str]:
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
        f"""CREATE TABLE IF NOT EXISTS xj2_inbound_quarantine (
        quarantine_id VARCHAR(64) PRIMARY KEY, owner_id VARCHAR(160) NOT NULL,
        workbench_id VARCHAR(160), account_uid VARCHAR(80), peer_uid VARCHAR(160),
        target_event_id VARCHAR(160), state VARCHAR(24) NOT NULL, reason VARCHAR(160) NOT NULL,
        envelope_hash VARCHAR(64) NOT NULL, envelope_json {text} NOT NULL,
        attempts BIGINT NOT NULL, created_at DOUBLE NOT NULL, updated_at DOUBLE NOT NULL,
        UNIQUE(owner_id,envelope_hash))""",
    ]
    by_name = {}
    for sql in ddl:
        name = sql.split("CREATE TABLE IF NOT EXISTS ", 1)[1].split(" ", 1)[0]
        by_name[name] = sql
    if tuple(by_name) != TABLES:
        raise ValueError("Schema table definitions differ from TABLES")
    return by_name


def statements(mysql: bool = False, *, index_definitions: bool = False) -> list:
    """Fresh-install DDL in TABLES order; MySQL inlines each table's KEY clauses.

    index_definitions=True returns the (table, name, columns) index list instead.
    """
    ddl = tables(mysql)
    indexes = [
        ("xj2_thread", "idx_xj2_thread_physical", "account_uid,peer_uid"),
        ("xj2_session_reset", "idx_xj2_reset_scope", "owner_id,account_uid,state"),
        ("xj2_group", "idx_xj2_owner", "owner_id,bond_code"),
        ("xj2_peer", "idx_xj2_peer_thread", "thread_id,group_id"),
        ("xj2_message", "idx_xj2_message_order", "thread_id,source_seq,message_id"),
        ("xj2_scope", "idx_xj2_scope_member", "member_id,message_id"),
        ("xj2_analysis", "idx_xj2_analysis_work", "thread_id,state,lease_until"),
        ("xj2_command", "idx_xj2_cmd_pending", "thread_id,state,created_at"),
        ("xj2_command", "idx_xj2_cmd_group", "group_id,state"),
        ("xj2_decision", "idx_xj2_decision_member", "member_id,created_at"),
        ("xj2_batch", "idx_xj2_batch_owner", "owner_id,created_at"),
        ("xj2_audit", "idx_xj2_audit_owner", "owner_id,created_at"),
        ("xj2_command_member", "idx_xj2_command_member", "member_id,command_id"),
        ("xj2_message", "idx_xj2_message_target", "target_id"),
        ("xj2_audit", "idx_xj2_audit_entity", "owner_id,kind,entity_id"),
        ("xj2_command", "idx_xj2_cmd_expiry", "state,expires_at"),
        ("xj2_session_reset", "idx_xj2_reset_state", "state,created_at"),
        ("xj2_inbound_quarantine", "idx_xj2_quarantine_owner", "owner_id,state,created_at"),
        ("xj2_inbound_quarantine", "idx_xj2_quarantine_target", "owner_id,peer_uid,target_event_id"),
    ]
    if index_definitions:
        return indexes
    if not mysql:
        return ([ddl[table] for table in TABLES]
                + [f"DROP INDEX IF EXISTS {name}" for _table, name in RETIRED_INDEXES]
                + [f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({cols})" for table, name, cols in indexes])
    result = []
    for table in TABLES:
        sql = ddl[table]
        keys = [f"KEY {name} ({cols})" for target, name, cols in indexes if target == table]
        if keys:
            sql = sql[:-1] + ", " + ", ".join(keys) + ")"
        result.append(sql + " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin")
    return result

"""Bounded, additive reply-context migration; no database/table recreation."""
from __future__ import annotations

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import atomic_json, read_env
from database_upgrade import (connection_options, verify_server, migration_connection, AdditiveMigrationJournal, query,
                              execute, landed_check)
from sysutil import DATABASE

TABLE = 'xj2_message'
DDL = 'ALTER TABLE `' + DATABASE + '`.`' + TABLE + '` ADD COLUMN `reply_json` LONGTEXT NULL'
BASE_TYPES = {
    'message_id': ('varchar', 'NO', 64), 'thread_id': ('varchar', 'NO', 64),
    'event_id': ('varchar', 'NO', 160), 'content_hash': ('varchar', 'NO', 64),
    'source_seq': ('bigint', 'NO', None), 'ingest_revision': ('bigint', 'NO', None),
    'direction': ('varchar', 'NO', 8), 'kind': ('varchar', 'NO', 16),
    'text': ('longtext', 'NO', None), 'native_id': ('varchar', 'YES', 160),
    'target_id': ('varchar', 'YES', 64), 'occurred_at': ('double', 'NO', None),
    'received_at': ('double', 'NO', None), 'trade_day': ('varchar', 'NO', 10),
    'historical': ('int', 'NO', None),
}

BASE_COLUMNS = set(BASE_TYPES)


class MigrationError(ValueError):
    pass


def inspect(connection):
    row = query(connection, 'SELECT DATABASE() AS database_name', one=True)
    if row != {'database_name': DATABASE}:
        raise MigrationError('MIGRATION_DATABASE_IDENTITY_MISMATCH')
    tables = query(connection, 'SELECT TABLE_TYPE FROM information_schema.TABLES '
                   'WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s', (DATABASE, TABLE))
    if tables != [{'TABLE_TYPE': 'BASE TABLE'}]:
        raise MigrationError('MIGRATION_EXISTING_MESSAGE_TABLE_REQUIRED')
    columns = query(connection, 'SELECT COLUMN_NAME,DATA_TYPE,IS_NULLABLE,COLUMN_DEFAULT,EXTRA,CHARACTER_MAXIMUM_LENGTH '
                    'FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s',
                    (DATABASE, TABLE))
    names = {item['COLUMN_NAME'] for item in columns}
    if names not in (BASE_COLUMNS, BASE_COLUMNS | {'reply_json'}):
        raise MigrationError('MIGRATION_MESSAGE_SCHEMA_UNRECOGNIZED')
    for item in columns:
        name = item['COLUMN_NAME']
        if name not in BASE_TYPES:
            continue
        kind, nullable, length = BASE_TYPES[name]
        if (item['DATA_TYPE'].lower() != kind or item['IS_NULLABLE'] != nullable
                or item['COLUMN_DEFAULT'] is not None or item['EXTRA']
                or length is not None and item['CHARACTER_MAXIMUM_LENGTH'] != length):
            raise MigrationError('MIGRATION_MESSAGE_COLUMN_INCOMPATIBLE')
    reply = next((item for item in columns if item['COLUMN_NAME'] == 'reply_json'), None)
    if reply and (reply['DATA_TYPE'].lower() != 'longtext' or reply['IS_NULLABLE'] != 'YES'
                  or reply['COLUMN_DEFAULT'] is not None or reply['EXTRA']):
        raise MigrationError('MIGRATION_REPLY_COLUMN_INCOMPATIBLE')
    return bool(reply)


def run(prefix, *, apply=False, connect=None):
    """Caller holds the deployment lock and stops the service during apply.

    The backup is the original table definition; existing row values are never
    rewritten. A successful DDL is retained on application rollback, because the
    old reader accepts the additive nullable column.
    """
    prefix = Path(prefix)
    values = read_env(prefix / 'config/xunjia.env')
    options = connection_options(values.get('XUNJIA_DATABASE_URL'))
    journal = AdditiveMigrationJournal(prefix / 'deployments/reply-migration', options, DDL, MigrationError, 'MIGRATION', atomic_json)
    with migration_connection(options, connect, verify_server, MigrationError,
                              'MIGRATION_DATABASE_CHECK_FAILED_VERIFY_CONNECTIVITY_AND_ALTER_PRIVILEGE') as connection:
        exists = inspect(connection)
        report = {'database': DATABASE, 'migration': 'reply_json', 'ddl_executed': False,
                  'column_verified': exists, 'schema_backup_only': True}
        if not apply:
            return {**report, 'status': 'ALREADY_APPLIED' if exists else 'MIGRATION_REQUIRED'}
        if exists:
            if journal.prior:
                journal.status('VERIFIED')
            return {**report, 'status': 'ALREADY_APPLIED'}
        landed = landed_check(options, connect, lambda fresh: verify_server(fresh), inspect)
        with journal.change(lambda: query(connection, 'SHOW CREATE TABLE `' + DATABASE + '`.`' + TABLE + '`', one=True),
                            'MIGRATION_PREVIOUS_ATTEMPT_REQUIRES_DBA_RECONCILIATION', landed):
            execute(connection, DDL)
            if not inspect(connection):
                raise MigrationError('MIGRATION_COLUMN_VERIFICATION_FAILED')
        return {**report, 'status': 'MIGRATION_VERIFIED', 'ddl_executed': True, 'column_verified': True,
                'verified_after_failure': journal.verified_after_failure}

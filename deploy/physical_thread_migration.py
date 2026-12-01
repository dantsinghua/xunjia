"""Explicit additive index migrations (006 physical index; 007 via run_review; market indexes via
run_quote_indexes); retain data and never replay uncertain DDL."""
from __future__ import annotations
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import atomic_json, read_env
from database_upgrade import (connection_options, verify_server, migration_connection, AdditiveMigrationJournal, query,
                              execute, identifier, index_exists, index_absent, landed_check, QB_INDEXES)
from sysutil import DATABASE
from server.db import Transaction
from server.negotiation.schema import migrate_physical_thread_index, migrate_review_schema, review_indexes, RETIRED_INDEXES

DDL = 'CREATE INDEX idx_xj2_thread_physical ON xj2_thread (account_uid,peer_uid)'
PUBLIC_ERROR_CODES = frozenset({
    'PHYSICAL_INDEX_DATABASE_IDENTITY_MISMATCH', 'PHYSICAL_INDEX_EXISTING_THREAD_TABLE_REQUIRED',
    'PHYSICAL_INDEX_JOURNAL_PATH_INVALID', 'PHYSICAL_INDEX_JOURNAL_IDENTITY_MISMATCH',
    'PHYSICAL_INDEX_PREVIOUS_ATTEMPT_REQUIRES_RECONCILIATION',
    'PHYSICAL_INDEX_OUTCOME_UNKNOWN_RETRY_CHECK_FIRST', 'PHYSICAL_INDEX_DATABASE_CHECK_FAILED',
    'PHYSICAL_THREAD_INDEX_INCOMPATIBLE', 'PHYSICAL_THREAD_INDEX_NOT_READY', 'UPGRADE_PYMYSQL_REQUIRED',
    'REVIEW_SCHEMA_NOT_READY', 'REVIEW_INDEX_INCOMPATIBLE', 'REVIEW_QUARANTINE_TABLE_INCOMPATIBLE',
    'QUOTE_INDEX_INCOMPATIBLE', 'QUOTE_INDEX_COLUMNS_MISSING', 'QUOTE_INDEX_NOT_READY',
})


class MigrationError(ValueError):
    """Only fixed public codes may cross the capsule diagnostic boundary."""


def require_database(connection):
    if query(connection, 'SELECT DATABASE() AS database_name', one=True) != {'database_name': DATABASE}:
        raise MigrationError('PHYSICAL_INDEX_DATABASE_IDENTITY_MISMATCH')


def show_create(connection, table):
    return lambda: query(connection, 'SHOW CREATE TABLE ' + identifier(DATABASE) + '.' + identifier(table), one=True)


def inspect(connection, *, apply=False):
    require_database(connection)
    tables = query(connection, 'SELECT TABLE_TYPE FROM information_schema.TABLES '
                   'WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s', (DATABASE, 'xj2_thread'))
    if tables != [{'TABLE_TYPE': 'BASE TABLE'}]:
        raise MigrationError('PHYSICAL_INDEX_EXISTING_THREAD_TABLE_REQUIRED')
    try:
        return migrate_physical_thread_index(Transaction(connection, True), apply=apply)
    except ValueError as exc:
        code = str(exc)
        raise MigrationError(code if code in PUBLIC_ERROR_CODES else 'PHYSICAL_INDEX_DATABASE_CHECK_FAILED') from None


def run(prefix, *, apply=False, connect=None):
    """Caller holds the deployment lock and keeps the business service stopped."""
    prefix = Path(prefix)
    options = connection_options(read_env(prefix / 'config/xunjia.env').get('XUNJIA_DATABASE_URL'))
    journal = AdditiveMigrationJournal(prefix / 'deployments/physical-thread-index', options, DDL, MigrationError, 'PHYSICAL_INDEX', atomic_json)
    with migration_connection(options, connect, verify_server, MigrationError,
                              'PHYSICAL_INDEX_DATABASE_CHECK_FAILED', missing_driver='UPGRADE_PYMYSQL_REQUIRED') as connection:
        checked = inspect(connection)
        report = {'database': DATABASE, 'index': 'idx_xj2_thread_physical',
                  'ddl_executed': False, 'index_verified': checked['ready'], 'additive_only': True}
        if not apply:
            return {**report, 'status': 'ALREADY_APPLIED' if checked['ready'] else 'MIGRATION_REQUIRED'}
        if checked['ready']:
            if journal.prior:
                journal.status('VERIFIED')
            return {**report, 'status': 'ALREADY_APPLIED'}
        landed = landed_check(options, connect, lambda fresh: verify_server(fresh),
                              lambda fresh: index_exists(fresh, 'xj2_thread', 'idx_xj2_thread_physical',
                                                         ('account_uid', 'peer_uid')))
        with journal.change(show_create(connection, 'xj2_thread'),
                            'PHYSICAL_INDEX_PREVIOUS_ATTEMPT_REQUIRES_RECONCILIATION', landed):
            checked = inspect(connection, apply=True)
        return {**report, 'status': 'MIGRATION_VERIFIED', 'ddl_executed': True,
                'index_verified': journal.verified_after_failure or checked['ready'],
                'verified_after_failure': journal.verified_after_failure}


REVIEW_DDL = 'sql/oceanbase/007_review_indexes_quarantine.sql'


def inspect_review(connection, *, apply=False):
    require_database(connection)
    try:
        return migrate_review_schema(Transaction(connection, True), apply=apply)
    except ValueError as exc:
        code = str(exc)
        public = code in PUBLIC_ERROR_CODES or code.startswith('REVIEW_INDEX_INCOMPATIBLE:idx_xj2_')
        raise MigrationError(code if public else 'PHYSICAL_INDEX_DATABASE_CHECK_FAILED') from None


def review_landed(connection):
    """Confirm the table shape, uniqueness and indexes with the same checks as a normal upgrade."""
    return inspect_review(connection)['ready']


def run_review(prefix, *, apply=False, connect=None):
    """007: quarantine table + review indexes + retired redundant indexes; service stopped, same journal rules."""
    prefix = Path(prefix)
    options = connection_options(read_env(prefix / 'config/xunjia.env').get('XUNJIA_DATABASE_URL'))
    journal = AdditiveMigrationJournal(prefix / 'deployments/review-schema-007', options, REVIEW_DDL, MigrationError, 'PHYSICAL_INDEX', atomic_json)
    with migration_connection(options, connect, verify_server, MigrationError,
                              'PHYSICAL_INDEX_DATABASE_CHECK_FAILED', missing_driver='UPGRADE_PYMYSQL_REQUIRED') as connection:
        checked = inspect_review(connection)
        report = {'database': DATABASE, 'migration': '007_review_indexes_quarantine', 'ddl_executed': False,
                  'schema_verified': checked['ready'], 'pending': checked['pending']}
        if not apply:
            return {**report, 'status': 'ALREADY_APPLIED' if checked['ready'] else 'MIGRATION_REQUIRED'}
        if checked['ready']:
            if journal.prior:
                journal.status('VERIFIED')
            return {**report, 'status': 'ALREADY_APPLIED'}
        landed = landed_check(options, connect, lambda fresh: verify_server(fresh), review_landed)
        with journal.change(show_create(connection, 'xj2_message'),
                            'PHYSICAL_INDEX_PREVIOUS_ATTEMPT_REQUIRES_RECONCILIATION', landed):
            inspect_review(connection, apply=True)
        return {**report, 'status': 'MIGRATION_VERIFIED', 'ddl_executed': True, 'schema_verified': True, 'pending': [],
                'verified_after_failure': journal.verified_after_failure}


QUOTE_DDL = 'app/collector/migrate_qb_live_indexes.sql'
QUOTE_TABLE = 'qb_live_best_quote'


def quote_pending(connection):
    """Missing market-table indexes; None when this database has no market table to migrate."""
    require_database(connection)
    if not query(connection, 'SELECT TABLE_TYPE FROM information_schema.TABLES WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s '
                 "AND TABLE_TYPE='BASE TABLE'", (DATABASE, QUOTE_TABLE)):
        return None
    columns = {row['COLUMN_NAME'] for row in query(
        connection, 'SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s',
        (DATABASE, QUOTE_TABLE))}
    if not {column for _, _, wanted in QB_INDEXES for column in wanted} <= columns:
        raise MigrationError('QUOTE_INDEX_COLUMNS_MISSING')
    pending = []
    for table, index, wanted in QB_INDEXES:
        if index_exists(connection, table, index, wanted):
            continue
        if not index_absent(connection, table, index):
            raise MigrationError('QUOTE_INDEX_INCOMPATIBLE')
        pending.append((table, index, wanted))
    return pending


def run_quote_indexes(prefix, *, apply=False, connect=None):
    """Market indexes of an existing qb_live_best_quote in xunjia_business; additive, same journal rules."""
    prefix = Path(prefix)
    options = connection_options(read_env(prefix / 'config/xunjia.env').get('XUNJIA_DATABASE_URL'))
    journal = AdditiveMigrationJournal(prefix / 'deployments/quote-indexes', options, QUOTE_DDL, MigrationError, 'PHYSICAL_INDEX', atomic_json)
    with migration_connection(options, connect, verify_server, MigrationError,
                              'PHYSICAL_INDEX_DATABASE_CHECK_FAILED', missing_driver='UPGRADE_PYMYSQL_REQUIRED') as connection:
        pending = quote_pending(connection)
        report = {'database': DATABASE, 'migration': 'qb_live_indexes', 'ddl_executed': False,
                  'pending': [index for _, index, _ in pending or ()]}
        if pending is None:
            return {**report, 'status': 'NOT_APPLICABLE'}
        if not pending:
            if apply and journal.prior:
                journal.status('VERIFIED')
            return {**report, 'status': 'ALREADY_APPLIED'}
        if not apply:
            return {**report, 'status': 'MIGRATION_REQUIRED'}
        landed = landed_check(options, connect, lambda fresh: verify_server(fresh),
                              lambda fresh: all(index_exists(fresh, *entry) for entry in QB_INDEXES))
        with journal.change(show_create(connection, QUOTE_TABLE),
                            'PHYSICAL_INDEX_PREVIOUS_ATTEMPT_REQUIRES_RECONCILIATION', landed):
            for table, index, wanted in pending:
                execute(connection, 'CREATE INDEX ' + identifier(index) + ' ON ' + identifier(DATABASE) + '.'
                        + identifier(table) + ' (' + ','.join(identifier(column) for column in wanted) + ')')
            if quote_pending(connection):
                raise MigrationError('QUOTE_INDEX_NOT_READY')
        return {**report, 'status': 'MIGRATION_VERIFIED', 'ddl_executed': True, 'pending': [],
                'verified_after_failure': journal.verified_after_failure}

"""Explicit additive index migration; retain data and never replay uncertain DDL."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import atomic_json, read_env
from database_upgrade import connection_options, verify_server, query
from server.db import Transaction
from server.negotiation.schema import migrate_physical_thread_index

DATABASE = 'xunjia_business'
DDL = 'CREATE INDEX idx_xj2_thread_physical ON xj2_thread (account_uid,peer_uid)'
PUBLIC_ERROR_CODES = frozenset({
    'PHYSICAL_INDEX_DATABASE_IDENTITY_MISMATCH', 'PHYSICAL_INDEX_EXISTING_THREAD_TABLE_REQUIRED',
    'PHYSICAL_INDEX_JOURNAL_PATH_INVALID', 'PHYSICAL_INDEX_JOURNAL_IDENTITY_MISMATCH',
    'PHYSICAL_INDEX_PREVIOUS_ATTEMPT_REQUIRES_RECONCILIATION',
    'PHYSICAL_INDEX_OUTCOME_UNKNOWN_RETRY_CHECK_FIRST', 'PHYSICAL_INDEX_DATABASE_CHECK_FAILED',
    'PHYSICAL_THREAD_INDEX_INCOMPATIBLE', 'PHYSICAL_THREAD_INDEX_NOT_READY', 'UPGRADE_PYMYSQL_REQUIRED',
})


class MigrationError(ValueError):
    """Only fixed public codes may cross the capsule diagnostic boundary."""


def inspect(connection, *, apply=False):
    if query(connection, 'SELECT DATABASE() AS database_name', one=True) != {'database_name': DATABASE}:
        raise MigrationError('PHYSICAL_INDEX_DATABASE_IDENTITY_MISMATCH')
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
    identity = hashlib.sha256(json.dumps([options['host'], options['port'], DATABASE]).encode()).hexdigest()
    folder = prefix / 'deployments/physical-thread-index'
    state = folder / 'journal.json'
    if folder.resolve() != folder or state.is_symlink():
        raise MigrationError('PHYSICAL_INDEX_JOURNAL_PATH_INVALID')
    prior = json.loads(state.read_text()) if state.exists() else None
    if prior and (prior.get('database_identity') != identity or prior.get('ddl') != DDL):
        raise MigrationError('PHYSICAL_INDEX_JOURNAL_IDENTITY_MISMATCH')
    connection = None
    try:
        if connect is None:
            try:
                import pymysql
            except ImportError:
                raise MigrationError('UPGRADE_PYMYSQL_REQUIRED') from None
            connect = lambda **kw: pymysql.connect(**kw, cursorclass=pymysql.cursors.DictCursor)
        connection = connect(**options)
        verify_server(connection); connection.select_db(DATABASE)
        checked = inspect(connection)
        report = {'database': DATABASE, 'index': 'idx_xj2_thread_physical',
                  'ddl_executed': False, 'index_verified': checked['ready'], 'additive_only': True}
        if not apply:
            return {**report, 'status': 'ALREADY_APPLIED' if checked['ready'] else 'MIGRATION_REQUIRED'}
        record = {'database_identity': identity, 'ddl': DDL}
        if checked['ready']:
            if prior:atomic_json(state, {**record, 'status': 'VERIFIED'})
            return {**report, 'status': 'ALREADY_APPLIED'}
        if prior:
            raise MigrationError('PHYSICAL_INDEX_PREVIOUS_ATTEMPT_REQUIRES_RECONCILIATION')
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_json(folder / 'schema-before.json', query(connection,
                    'SHOW CREATE TABLE `xunjia_business`.`xj2_thread`', one=True))
        atomic_json(state, {**record, 'status': 'STARTED'})
        try:
            checked = inspect(connection, apply=True)
        except BaseException:
            atomic_json(state, {**record, 'status': 'UNKNOWN'})
            raise MigrationError('PHYSICAL_INDEX_OUTCOME_UNKNOWN_RETRY_CHECK_FIRST') from None
        atomic_json(state, {**record, 'status': 'VERIFIED'})
        return {**report, 'status': 'MIGRATION_VERIFIED', 'ddl_executed': True,
                'index_verified': checked['ready']}
    except MigrationError:
        raise
    except Exception:
        raise MigrationError('PHYSICAL_INDEX_DATABASE_CHECK_FAILED') from None
    finally:
        if connection is not None:connection.close()

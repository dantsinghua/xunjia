"""Provision the canonical business-database QA tables before application cutover.

The caller owns the deployment lock and has stopped the old application for
apply. No grants, database creation, deletion or cross-schema writes occur.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import atomic_json, read_env
from database_upgrade import (connection_options, verify_server, migration_connection, query, execute, safe_failure,
                              landed_after_failure, DDL_READ_TIMEOUT)
from sysutil import DATABASE


SCHEMA = {
    'xj2_qa_session': {'id': ('varchar',64), 'owner': ('varchar',160), 'title': ('varchar',200),
                     'created_at': ('double',None), 'updated_at': ('double',None)},
    'xj2_qa_turn': {'id': ('varchar',64), 'owner': ('varchar',160), 'session_id': ('varchar',64),
                  'request_id': ('varchar',128), 'question': ('text',None), 'state': ('varchar',16),
                  'result': ('longtext',None), 'created_at': ('double',None), 'updated_at': ('double',None)},
    'xj2_qa_meta': {'key': ('varchar',192), 'value': ('double',None)},
    'xj2_qa_import': {'source': ('varchar',160), 'session_id': ('varchar',64), 'imported_at': ('double',None)},
}
INDEXES = {
    'xj2_qa_session': {'PRIMARY': (0,['id']), 'idx_xj2_qa_session_owner': (1,['owner','updated_at','id'])},
    'xj2_qa_turn': {'PRIMARY': (0,['id']), 'uq_xj2_qa_request': (0,['owner','request_id']),
                   'idx_xj2_qa_turn_session': (1,['session_id','created_at','id'])},
    'xj2_qa_meta': {'PRIMARY': (0,['key'])}, 'xj2_qa_import': {'PRIMARY': (0,['source'])},
}


# Fixed public protocol, mirrored by server.upgrade_diagnostics without importing
# migration/database dependencies into the running application.
PUBLIC_ERROR_CODES = frozenset({
    'QA_HISTORY_COLUMNS_INCOMPATIBLE',
    'QA_HISTORY_COLUMN_INCOMPATIBLE',
    'QA_HISTORY_DATABASE_IDENTITY_MISMATCH',
    'QA_HISTORY_DDL_OUTCOME_UNKNOWN',
    'QA_HISTORY_DDL_PERMISSION_DENIED',
    'QA_HISTORY_DDL_REQUIRES_DBA_RECONCILIATION',
    'QA_HISTORY_DDL_VERIFIED_AFTER_TIMEOUT_RETRY',
    'QA_HISTORY_INDEX_INCOMPATIBLE',
    'QA_HISTORY_JOURNAL_IDENTITY_MISMATCH',
    'QA_HISTORY_JOURNAL_PATH_INVALID',
    'QA_HISTORY_JOURNAL_PERMISSIONS',
    'QA_HISTORY_MIGRATION_FAILED_VERIFY_CONNECT_CREATE_AND_WRITE_PRIVILEGES',
    'QA_HISTORY_PARTIAL_INDEX_FORBIDDEN',
    'QA_HISTORY_SCHEMA_SOURCE_INVALID',
    'QA_HISTORY_TABLE_INCOMPATIBLE',
    'QA_HISTORY_TABLE_NOT_CREATED',
    'QA_HISTORY_TABLE_OUTSIDE_MIGRATION',
})


class MigrationError(ValueError):
    """Fixed diagnostics only; never return connection errors or source rows."""


def encoded(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',', ':'),allow_nan=False)


def table(name):
    if name not in SCHEMA:
        raise MigrationError('QA_HISTORY_TABLE_OUTSIDE_MIGRATION')
    return '`'+DATABASE+'`.`'+name+'`'


def statements():
    source = Path(__file__).resolve().parents[1] / 'sql/oceanbase/005_qa_history.sql'
    text = re.sub(r'--[^\r\n]*', '', source.read_text(encoding='utf8'))
    result = [part.strip() for part in text.split(';') if part.strip()]
    if len(result) != len(SCHEMA):
        raise MigrationError('QA_HISTORY_SCHEMA_SOURCE_INVALID')
    qualified = {}
    for name, sql in zip(SCHEMA, result):
        head = 'CREATE TABLE IF NOT EXISTS `'+name+'` ('
        if (not sql.startswith(head) or '.' in sql.split('(',1)[0] or DATABASE.lower() in sql.lower()
                or re.search(r'\b(DROP|TRUNCATE|ALTER|GRANT|INSERT|DELETE|UPDATE|REPLACE|SELECT|REFERENCES|USE)\b',sql,re.I)):
            raise MigrationError('QA_HISTORY_SCHEMA_SOURCE_INVALID')
        # The source names no database; execution stays qualified to the verified one.
        qualified[name] = 'CREATE TABLE IF NOT EXISTS '+table(name)+' ('+sql[len(head):]
    return qualified


def inspect(connection):
    if query(connection,'SELECT DATABASE() AS database_name',one=True) != {'database_name': DATABASE}:
        raise MigrationError('QA_HISTORY_DATABASE_IDENTITY_MISMATCH')
    found = {}
    for name, expected in SCHEMA.items():
        rows = query(connection,'SELECT TABLE_TYPE,TABLE_COLLATION FROM information_schema.TABLES '
                     'WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s',(DATABASE,name))
        if not rows:
            continue
        if rows != [{'TABLE_TYPE':'BASE TABLE','TABLE_COLLATION':'utf8mb4_bin'}]:
            raise MigrationError('QA_HISTORY_TABLE_INCOMPATIBLE')
        columns = query(connection,'SELECT COLUMN_NAME,DATA_TYPE,IS_NULLABLE,CHARACTER_MAXIMUM_LENGTH,EXTRA '
                        'FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s',(DATABASE,name))
        if {r['COLUMN_NAME'] for r in columns} != set(expected):
            raise MigrationError('QA_HISTORY_COLUMNS_INCOMPATIBLE')
        for row in columns:
            kind,length = expected[row['COLUMN_NAME']]
            if (row['DATA_TYPE'].lower()!=kind or row['IS_NULLABLE']!='NO' or row['EXTRA']
                    or length is not None and row['CHARACTER_MAXIMUM_LENGTH']!=length):
                raise MigrationError('QA_HISTORY_COLUMN_INCOMPATIBLE')
        indexes = query(connection,'SELECT INDEX_NAME,NON_UNIQUE,SEQ_IN_INDEX,COLUMN_NAME,SUB_PART '
                        'FROM information_schema.STATISTICS WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s '
                        'ORDER BY INDEX_NAME,SEQ_IN_INDEX',(DATABASE,name))
        actual = {}
        for row in indexes:
            if row['SUB_PART'] is not None:
                raise MigrationError('QA_HISTORY_PARTIAL_INDEX_FORBIDDEN')
            value = actual.setdefault(row['INDEX_NAME'],(int(row['NON_UNIQUE']),[]))
            value[1].append(row['COLUMN_NAME'])
        if actual != INDEXES[name]:
            raise MigrationError('QA_HISTORY_INDEX_INCOMPATIBLE')
        query(connection,'SELECT '+','.join('`'+key+'`' for key in expected)+' FROM '+table(name)+' LIMIT 0')
        found[name] = True
    return found


def write(connection, sql, args=()):
    with closing(connection.cursor()) as cursor:
        cursor.execute(sql, args)


def verify_writes(connection):
    """Exercise required privileges with statements that cannot change a row."""
    for name,columns in SCHEMA.items():
        values=tuple(0 if kind=='double' else '' for kind,_ in columns.values())
        write(connection,'INSERT INTO '+table(name)+' ('+','.join('`'+key+'`' for key in columns)+
              ') SELECT '+','.join('%s' for _ in columns)+' WHERE 1=0',values)
        if name!='xj2_qa_import':
            key=next(iter(columns))
            write(connection,'UPDATE '+table(name)+' SET `'+key+'`=`'+key+'` WHERE 1=0')
    write(connection,'DELETE FROM '+table('xj2_qa_import')+' WHERE 1=0')


def run(prefix, *, apply=False, connect=None):
    prefix=Path(prefix).absolute()
    folder=prefix/'deployments/qa-history-migration'
    if folder.resolve()!=folder:
        raise MigrationError('QA_HISTORY_JOURNAL_PATH_INVALID')
    state=folder/'journal.json'
    if state.is_symlink():raise MigrationError('QA_HISTORY_JOURNAL_PATH_INVALID')
    values=read_env(prefix/'config/xunjia.env')
    options=connection_options(values.get('XUNJIA_DATABASE_URL'))
    identity=hashlib.sha256(encoded([options['host'],options['port'],options['user'],DATABASE]).encode()).hexdigest()
    ddl=statements();ddl_hash=hashlib.sha256(encoded(ddl).encode()).hexdigest()
    prior=json.loads(state.read_text()) if state.exists() else None
    if prior and (prior.get('database_identity')!=identity or prior.get('ddl_sha256')!=ddl_hash):
        raise MigrationError('QA_HISTORY_JOURNAL_IDENTITY_MISMATCH')
    with migration_connection(options, connect, verify_server, MigrationError,
                              'QA_HISTORY_MIGRATION_FAILED_VERIFY_CONNECT_CREATE_AND_WRITE_PRIVILEGES') as connection:
        present=inspect(connection)
        report={'database':DATABASE,'migration':'qa_history','ddl_executed':False,'tables_verified':len(present)}
        metadata=query(connection,"SELECT value FROM "+table('xj2_qa_meta')+" WHERE `key`='created_at'",one=True) if 'xj2_qa_meta' in present else None
        required=len(present)!=len(SCHEMA) or metadata is None
        if not apply:
            return {**report,'status':'MIGRATION_REQUIRED' if required else 'ALREADY_APPLIED'}
        folder.mkdir(parents=True,exist_ok=True,mode=0o700)
        if folder.stat().st_mode & 0o077:
            raise MigrationError('QA_HISTORY_JOURNAL_PERMISSIONS')
        if not (folder/'schema-before.json').exists():
            atomic_json(folder/'schema-before.json',{name:query(connection,'SHOW CREATE TABLE '+table(name),one=True) for name in present})
        record={'database_identity':identity,'ddl_sha256':ddl_hash,'status':'STARTED',
                'steps':dict(prior.get('steps',{})) if prior else {}}
        atomic_json(state,record)
        for name,sql in ddl.items():
            if name in present:
                record['steps'][name]={'status':'VERIFIED'}
                continue
            if record['steps'].get(name,{}).get('status') in ('STARTED','UNKNOWN'):
                raise MigrationError('QA_HISTORY_DDL_REQUIRES_DBA_RECONCILIATION')
            record['steps'][name]={'status':'STARTED'};atomic_json(state,record)
            try:
                execute(connection,sql)
                present=inspect(connection)
                if name not in present:raise MigrationError('QA_HISTORY_TABLE_NOT_CREATED')
            except Exception as exc:
                failure=safe_failure(exc)
                status='REJECTED' if failure['database_error_code'] in (1044,1045,1142,1143,1227) else 'UNKNOWN'
                if status=='UNKNOWN' and landed_after_failure(
                        {**options,'read_timeout':DDL_READ_TIMEOUT},connect,verify_server,
                        lambda fresh,table_name=name:table_name in inspect(fresh)):
                    # The server completed the CREATE; only this session was lost.
                    record['steps'][name]={'status':'VERIFIED','verified_after':failure['error_type']}
                    record['status']='INTERRUPTED_RETRY'
                    atomic_json(state,record)
                    raise MigrationError('QA_HISTORY_DDL_VERIFIED_AFTER_TIMEOUT_RETRY') from None
                record['steps'][name]={'status':status,**failure};record['status']=status
                atomic_json(state,record)
                raise MigrationError('QA_HISTORY_DDL_PERMISSION_DENIED' if status=='REJECTED' else 'QA_HISTORY_DDL_OUTCOME_UNKNOWN') from None
            report['ddl_executed']=True
            record['steps'][name]={'status':'VERIFIED'};atomic_json(state,record)
        connection.begin()
        try:
            verify_writes(connection)
            if not query(connection,"SELECT value FROM "+table('xj2_qa_meta')+" WHERE `key`='created_at'",one=True):
                write(connection,"INSERT INTO "+table('xj2_qa_meta')+" (`key`,value) VALUES('created_at',%s)",(time.time(),))
            connection.commit()
        except Exception:
            connection.rollback();record['status']='METADATA_WRITE_NOT_CONFIRMED';atomic_json(state,record)
            raise
        record['status']='VERIFIED'
        atomic_json(state,record)
        return {**report,'tables_verified':len(present),'write_privileges_verified':True,
                'status':'MIGRATION_VERIFIED' if required else 'ALREADY_APPLIED'}

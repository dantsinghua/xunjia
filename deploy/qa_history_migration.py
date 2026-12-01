"""Add QA tables and retain/copy old SQLite history before application cutover.

The caller owns the deployment lock and has stopped the old application for
apply. No grants, database creation, deletion or cross-schema writes occur.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import atomic_json, fsync_dir, read_env
from database_upgrade import (connection_options, verify_server, migration_connection, query, execute, safe_failure,
                              landed_after_failure, DDL_READ_TIMEOUT)
from sysutil import DATABASE, exclusive_lock


SOURCE_TABLES = {'qa_session': 'xj2_qa_session', 'qa_turn': 'xj2_qa_turn',
                 'qa_history_meta': 'xj2_qa_meta', 'qa_history_import': 'xj2_qa_import'}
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
    'QA_HISTORY_BACKUP_PATH_INVALID',
    'QA_HISTORY_BACKUP_VERIFICATION_FAILED',
    'QA_HISTORY_BASELINE_CONFLICT',
    'QA_HISTORY_COLUMNS_INCOMPATIBLE',
    'QA_HISTORY_COLUMN_INCOMPATIBLE',
    'QA_HISTORY_DATABASE_IDENTITY_MISMATCH',
    'QA_HISTORY_DDL_OUTCOME_UNKNOWN',
    'QA_HISTORY_DDL_PERMISSION_DENIED',
    'QA_HISTORY_DDL_REQUIRES_DBA_RECONCILIATION',
    'QA_HISTORY_DDL_VERIFIED_AFTER_TIMEOUT_RETRY',
    'QA_HISTORY_IMPORT_COUNT_MISMATCH',
    'QA_HISTORY_INDEX_INCOMPATIBLE',
    'QA_HISTORY_JOURNAL_IDENTITY_MISMATCH',
    'QA_HISTORY_JOURNAL_PATH_INVALID',
    'QA_HISTORY_JOURNAL_PERMISSIONS',
    'QA_HISTORY_MIGRATION_FAILED_VERIFY_CONNECT_CREATE_AND_WRITE_PRIVILEGES',
    'QA_HISTORY_PARTIAL_INDEX_FORBIDDEN',
    'QA_HISTORY_PREVIOUS_IMPORT_IDENTITY_CHANGED',
    'QA_HISTORY_SCHEMA_SOURCE_INVALID',
    'QA_HISTORY_SOURCE_PREFIX_MISMATCH',
    'QA_HISTORY_SQLITE_COLUMNS_INCOMPATIBLE',
    'QA_HISTORY_SQLITE_DUPLICATE_REQUEST',
    'QA_HISTORY_SQLITE_IDENTITY_INVALID',
    'QA_HISTORY_SQLITE_IMPORT_ORPHAN',
    'QA_HISTORY_SQLITE_INTEGRITY_FAILED',
    'QA_HISTORY_SQLITE_META_UNRECOGNIZED',
    'QA_HISTORY_SQLITE_OWNER_MISMATCH',
    'QA_HISTORY_SQLITE_SCHEMA_UNRECOGNIZED',
    'QA_HISTORY_SQLITE_SOURCE_UNSAFE',
    'QA_HISTORY_SQLITE_TARGET_CONFLICT',
    'QA_HISTORY_SQLITE_TEXT_INVALID',
    'QA_HISTORY_SQLITE_TIMESTAMP_INVALID',
    'QA_HISTORY_SQLITE_TURN_INVALID',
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


def write_many(connection, sql, rows):
    with closing(connection.cursor()) as cursor:
        cursor.executemany(sql, rows)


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


@contextmanager
def sqlite_source(path):
    if not path.exists():
        yield None
        return
    if not path.is_file() or path.resolve()!=path or path.stat().st_mode & 0o077:
        raise MigrationError('QA_HISTORY_SQLITE_SOURCE_UNSAFE')
    source=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=15)
    source.row_factory=sqlite3.Row
    with closing(source):
        source.execute('BEGIN')
        if source.execute('PRAGMA quick_check').fetchone()[0]!='ok':
            raise MigrationError('QA_HISTORY_SQLITE_INTEGRITY_FAILED')
        names={r['name'] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'qa_session','qa_turn'} <= names or names-set(SOURCE_TABLES):
            raise MigrationError('QA_HISTORY_SQLITE_SCHEMA_UNRECOGNIZED')
        for name in names:
            columns=list(source.execute('PRAGMA table_info('+name+')'))
            expected=SCHEMA[SOURCE_TABLES[name]]
            if ({r['name'] for r in columns} != set(expected)
                    or [r['name'] for r in columns if r['pk']] != [next(iter(expected))]):
                raise MigrationError('QA_HISTORY_SQLITE_COLUMNS_INCOMPATIBLE')
        if source.execute('SELECT 1 FROM qa_turn GROUP BY owner,request_id HAVING COUNT(*)>1 LIMIT 1').fetchone():
            raise MigrationError('QA_HISTORY_SQLITE_DUPLICATE_REQUEST')
        if source.execute('SELECT 1 FROM qa_turn t LEFT JOIN qa_session s ON s.id=t.session_id '
                          'WHERE s.id IS NULL OR t.owner<>s.owner LIMIT 1').fetchone():
            raise MigrationError('QA_HISTORY_SQLITE_OWNER_MISMATCH')
        if 'qa_history_import' in names and source.execute('SELECT 1 FROM qa_history_import i LEFT JOIN qa_session s '
                'ON s.id=i.session_id WHERE s.id IS NULL LIMIT 1').fetchone():
            raise MigrationError('QA_HISTORY_SQLITE_IMPORT_ORPHAN')
        yield source


def source_rows(source):
    if source is None:return
    names={r['name'] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for old,new in SOURCE_TABLES.items():
        if old not in names:continue
        key=next(iter(SCHEMA[new]))
        for row in source.execute('SELECT * FROM '+old+' ORDER BY `'+key+'`'):
            data=dict(row)
            for column,(kind,length) in SCHEMA[new].items():
                value=data[column]
                if kind=='double':
                    if type(value) not in (int,float) or not math.isfinite(value):
                        raise MigrationError('QA_HISTORY_SQLITE_TIMESTAMP_INVALID')
                elif not isinstance(value,str) or length is not None and len(value)>length:
                    raise MigrationError('QA_HISTORY_SQLITE_TEXT_INVALID')
                elif column in ('id','owner','session_id','request_id','source') and not value:
                    raise MigrationError('QA_HISTORY_SQLITE_IDENTITY_INVALID')
            if new=='xj2_qa_turn' and (data['state'] not in ('pending','complete','failed')
                    or not isinstance(json.loads(data['result']),dict)):
                raise MigrationError('QA_HISTORY_SQLITE_TURN_INVALID')
            if new=='xj2_qa_meta' and data['key']!='created_at':
                raise MigrationError('QA_HISTORY_SQLITE_META_UNRECOGNIZED')
            yield new,data


def source_summary(source):
    digest=hashlib.sha256();counts={name:0 for name in SCHEMA}
    for name,row in source_rows(source):
        counts[name]+=1
        digest.update(encoded([name,row]).encode('utf8')+b'\n')
    return {'sha256':digest.hexdigest(),'counts':counts}


MUTABLE = {'xj2_qa_session': {'title','updated_at'}, 'xj2_qa_turn': {'id','state','result','updated_at'},
           'xj2_qa_meta': {'value'}, 'xj2_qa_import': set()}


def _hashes(name, value, identity_keys):
    fields={k:value[k] for k in MUTABLE[name]}
    if name=='xj2_qa_turn':fields={'fact':[value[k] for k in ('id','state','result')], 'updated_at':value['updated_at']}
    fields['identity']={k:value[k] for k in identity_keys}
    return {k:hashlib.sha256(encoded(v).encode()).hexdigest() for k,v in fields.items()}


def _marker_prefix(source):
    """`sqlite2:<source>:<table>:<identity>:` of a reserved per-row baseline marker."""
    parts=source.split(':',4)
    return ':'.join(parts[:4])+':' if len(parts)==5 and parts[0]=='sqlite2' else None


class TargetSnapshot:
    """One bulk read per table; lookups and buffered writes then stay in memory.

    The in-memory state is updated exactly as the per-row statements would have
    changed the target, so later rows observe the same values as before.
    """
    def __init__(self, connection, present, *, apply):
        self.rows={};self.requests={};self.prefixes={}
        self.imports='xj2_qa_import' in present
        for name in SCHEMA:
            if name not in present:continue
            key=next(iter(SCHEMA[name]))
            rows=query(connection,'SELECT * FROM '+table(name)+(' FOR UPDATE' if apply else ''))
            self.rows[name]={row[key]:row for row in rows}
        for row in self.rows.get('xj2_qa_turn',{}).values():
            self.requests[(row['owner'],row['request_id'])]=row
        for source in self.rows.get('xj2_qa_import',{}):
            prefix=_marker_prefix(source)
            if prefix:self.prefixes.setdefault(prefix,set()).add(source)
        self.updates={name:[] for name in SCHEMA};self.inserts={name:[] for name in SCHEMA}
        self.deleted=[]

    def present(self, name):
        return name in self.rows

    def marker(self, source):
        return self.rows.get('xj2_qa_import',{}).get(source)

    def existing(self, name, row):
        if name not in self.rows:return None
        found=self.rows[name].get(row[next(iter(SCHEMA[name]))])
        if found is None and name=='xj2_qa_turn':
            # Explicit retry changes the attempt ID, not owner/request identity.
            found=self.requests.get((row['owner'],row['request_id']))
        return found

    def baseline(self, prefix):
        result={}
        for source in self.prefixes.get(prefix,()):
            field,value=source[len(prefix):].split(':',1)
            result[field]=value
        return result

    def _index(self, name, row):
        self.rows[name][row[next(iter(SCHEMA[name]))]]=row
        if name=='xj2_qa_turn':self.requests[(row['owner'],row['request_id'])]=row
        if name=='xj2_qa_import':
            prefix=_marker_prefix(row['source'])
            if prefix:self.prefixes.setdefault(prefix,set()).add(row['source'])

    def update(self, name, existing, merged):
        key=next(iter(SCHEMA[name]))
        self.updates[name].append(tuple(merged[k] for k in SCHEMA[name])+(existing[key],))
        self.rows[name].pop(existing[key],None)
        if name=='xj2_qa_turn':self.requests.pop((existing['owner'],existing['request_id']),None)
        self._index(name,dict(merged))

    def insert(self, name, row):
        self.inserts[name].append(tuple(row[k] for k in SCHEMA[name]))
        self._index(name,dict(row))

    def replace_markers(self, prefix, markers):
        for source in self.prefixes.pop(prefix,set()):
            self.rows['xj2_qa_import'].pop(source,None)
            self.deleted.append((source,))
        for source,session_id in markers:
            self.insert('xj2_qa_import',{'source':source,'session_id':session_id,'imported_at':time.time()})

    def flush(self, connection):
        for name,columns in SCHEMA.items():
            key=next(iter(columns))
            if self.updates[name]:
                write_many(connection,'UPDATE '+table(name)+' SET '+','.join('`'+k+'`=%s' for k in columns)+
                           ' WHERE `'+key+'`=%s',self.updates[name])
            if name=='xj2_qa_import' and self.deleted:
                write_many(connection,'DELETE FROM '+table(name)+' WHERE source=%s',self.deleted)
            if self.inserts[name]:
                write_many(connection,'INSERT INTO '+table(name)+' ('+','.join('`'+k+'`' for k in columns)+') VALUES ('+
                           ','.join('%s' for _ in columns)+')',self.inserts[name])


def _merge(name, row, existing, baseline, current_hashes, identity_keys):
    """Three-way merge of a previously imported row; conflicts fail closed."""
    if (existing is None or any(existing[k]!=row[k] for k in identity_keys)
            or baseline.get('identity', current_hashes['identity']) != current_hashes['identity']):
        raise MigrationError('QA_HISTORY_PREVIOUS_IMPORT_IDENTITY_CHANGED')
    merged=dict(row)
    target_hashes=_hashes(name,existing,identity_keys)
    for field in current_hashes:
        if field=='identity':continue
        keys=('id','state','result') if field=='fact' else (field,)
        if current_hashes[field]==target_hashes[field] or target_hashes[field]==baseline.get(field):continue
        if current_hashes[field]==baseline.get(field):
            for part in keys:merged[part]=existing[part]
        elif field=='updated_at' and name=='xj2_qa_session':merged[field]=max(row[field],existing[field])
        elif field=='value' and name=='xj2_qa_meta':merged[field]=min(row[field],existing[field])
        else:raise MigrationError('QA_HISTORY_SQLITE_TARGET_CONFLICT')
    return merged


def transfer(connection, source, present, source_identity, *, apply=False, legacy_baseline=None):
    """Exact comparisons precede inserts; markers allow legitimate later edits.

    An already imported source row may have a newer target result/title, but its
    owner and immutable identity must still match. Unmarked conflicts fail closed.
    """
    counts={name:0 for name in SCHEMA};missing=0;unmarked=0
    target=TargetSnapshot(connection,present,apply=apply)
    source_prefix='sqlite2:'+hashlib.sha256(source_identity.encode()).hexdigest()[:16]+':'
    for name,row in source_rows(source):
        key=next(iter(SCHEMA[name]))
        identity_keys=set(row)-MUTABLE[name]
        marker='sqlite:'+source_identity+':'+name+':'+hashlib.sha256(encoded([name,row]).encode()).hexdigest()
        stable = [row.get('owner'), row['request_id']] if name=='xj2_qa_turn' else row[key]
        prefix=source_prefix+name.removeprefix('xj2_qa_')+':'+hashlib.sha256(encoded(stable).encode()).hexdigest()[:32]+':'
        imported=target.imports and target.marker(marker) is not None
        baseline=target.baseline(prefix) if target.imports and not imported else {}
        existing=target.existing(name,row)
        current_hashes=_hashes(name,row,identity_keys)
        if not baseline and existing is not None and target.imports:
            previous_marker='sqlite:'+source_identity+':'+name+':'+hashlib.sha256(encoded([name,existing]).encode()).hexdigest()
            if imported:
                baseline=current_hashes
            elif target.marker(previous_marker) is not None:
                baseline=_hashes(name,existing,identity_keys)
            elif legacy_baseline:
                saved=legacy_baseline(name,row,target.marker)
                if saved is not None:baseline=_hashes(name,saved,identity_keys)
        if not imported or baseline!=current_hashes:unmarked+=1
        if baseline or imported:
            merged=_merge(name,row,existing,baseline,current_hashes,identity_keys)
            if apply and merged!=existing:target.update(name,existing,merged)
        elif existing is not None and name=='xj2_qa_meta':
            if apply and row['value']<existing['value']:target.update(name,existing,{**existing,'value':row['value']})
        elif existing is not None and any(existing[k]!=row[k] for k in row):
            raise MigrationError('QA_HISTORY_SQLITE_TARGET_CONFLICT')
        elif existing is None:
            missing+=1
            if apply:target.insert(name,row)
        if apply:
            sid = row.get('session_id', row.get('id', '')) if name != 'xj2_qa_meta' else ''
            # Reserved, bounded per-row hash markers retain a three-way baseline
            # without storing answers in metadata or changing the production DDL.
            markers=[] if imported else [(marker,sid)]
            target.replace_markers(prefix,markers+[(prefix+field+':'+value,sid) for field,value in current_hashes.items()])
        counts[name]+=1
    if apply:
        target.flush(connection)
    return {'verified_rows':counts,'missing_rows':missing,'unmarked_rows':unmarked}


def retain_backup(source, folder, summary):
    """Only publish a verified, durable copy; never replace a formal backup.

    The deployment lock serializes migrations. This persistent local lock also
    serializes backup publishers. Each invocation owns only its mkstemp inode;
    abrupt-exit leftovers remain unpublished and do not block the next attempt.
    """
    backup=folder/('source-'+summary['sha256']+'.sqlite3')
    lock_path=folder/'.backup.lock'
    if lock_path.is_symlink() or backup.is_symlink():
        raise MigrationError('QA_HISTORY_BACKUP_PATH_INVALID')
    def private(lock):
        lock_stat=os.fstat(lock)
        if (not stat.S_ISREG(lock_stat.st_mode) or lock_stat.st_uid!=os.geteuid()
                or lock_stat.st_mode & 0o077 or lock_stat.st_nlink!=1):
            raise MigrationError('QA_HISTORY_BACKUP_PATH_INVALID')
    with exclusive_lock(lock_path,verify=private):
        temporary=None;fd=None
        try:
            if backup.is_symlink():raise MigrationError('QA_HISTORY_BACKUP_PATH_INVALID')
            if backup.exists():
                # A legacy zero-byte final file is ambiguous, even without a journal.
                # It must pass the same integrity gate; never infer it is disposable.
                with sqlite_source(backup) as saved:
                    if source_summary(saved)!=summary:
                        raise MigrationError('QA_HISTORY_BACKUP_VERIFICATION_FAILED')
                fd=os.open(backup,os.O_RDONLY|os.O_NOFOLLOW)
                os.fsync(fd);fsync_dir(folder)
                return
            fd,name=tempfile.mkstemp(prefix='source-'+summary['sha256']+'-',suffix='.pending',dir=folder)
            temporary=Path(name)
            owned=os.fstat(fd)
            with closing(sqlite3.connect(temporary)) as destination:
                source.backup(destination)
            with sqlite_source(temporary) as saved:
                if source_summary(saved)!=summary:
                    raise MigrationError('QA_HISTORY_BACKUP_VERIFICATION_FAILED')
            current=temporary.lstat()
            if (current.st_dev,current.st_ino)!=(owned.st_dev,owned.st_ino):
                raise MigrationError('QA_HISTORY_BACKUP_PATH_INVALID')
            os.fsync(fd)
            # link() atomically publishes without ever overwriting an existing file.
            # Both names are on the same filesystem. A crash here leaves a valid final.
            os.link(temporary,backup,follow_symlinks=False)
            fsync_dir(folder)
        finally:
            try:
                if temporary is not None:
                    try:current=temporary.lstat()
                    except FileNotFoundError:current=None
                    if current is not None and (current.st_dev,current.st_ino)==(owned.st_dev,owned.st_ino):
                        temporary.unlink()
                        fsync_dir(folder)
            finally:
                if fd is not None:os.close(fd)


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
    # QAHistory historically follows QAWorkflow's managed config prefix, not
    # the independently configurable collector state directory.
    if values.get('XUNJIA_PREFIX') and Path(values['XUNJIA_PREFIX'])!=prefix:
        raise MigrationError('QA_HISTORY_SOURCE_PREFIX_MISMATCH')
    source_path=prefix/'state/qa-history.db'
    if not source_path.is_absolute() or source_path.resolve()!=source_path:
        raise MigrationError('QA_HISTORY_SQLITE_SOURCE_UNSAFE')
    source_identity=hashlib.sha256(str(source_path).encode()).hexdigest()[:16]
    with migration_connection(options, connect, verify_server, MigrationError,
                              'QA_HISTORY_MIGRATION_FAILED_VERIFY_CONNECT_CREATE_AND_WRITE_PRIVILEGES') as connection:
        present=inspect(connection)
        backups={}
        def load_backups(names):
            """Open and verify each retained backup once; keep only its rows for lookup."""
            loaded=[]
            for backup in names:
                with sqlite_source(backup) as saved:
                    if source_summary(saved)['sha256'] != backup.stem.removeprefix('source-'):
                        raise MigrationError('QA_HISTORY_BACKUP_VERIFICATION_FAILED')
                    tables={}
                    for old,name in SOURCE_TABLES.items():
                        if not saved.execute("SELECT 1 FROM sqlite_master WHERE name=?",(old,)).fetchone():continue
                        key=next(iter(SCHEMA[name]));by_key={};by_request={}
                        for prior in saved.execute('SELECT * FROM '+old):
                            prior=dict(prior)
                            by_key[prior[key]]=prior
                            if name=='xj2_qa_turn':by_request.setdefault((prior['owner'],prior['request_id']),prior)
                        tables[name]=(by_key,by_request)
                    loaded.append(tables)
            return loaded
        def legacy_baseline(name,row,marker):
            names=tuple(backup for backup in sorted(folder.glob('source-*.sqlite3'),reverse=True)
                        if re.fullmatch(r'source-[0-9a-f]{64}\.sqlite3',backup.name))
            if names not in backups:backups.clear();backups[names]=load_backups(names)
            candidates=[]
            for tables in backups[names]:
                if name not in tables:continue
                by_key,by_request=tables[name]
                prior=by_key.get(row[next(iter(SCHEMA[name]))])
                if prior is None and name=='xj2_qa_turn':
                    prior=by_request.get((row['owner'],row['request_id']))
                if prior is None:continue
                proof=marker('sqlite:'+source_identity+':'+name+':'+hashlib.sha256(encoded([name,prior]).encode()).hexdigest())
                if proof:candidates.append((proof['imported_at'],prior))
            if not candidates:return None
            newest=max(stamp for stamp,_ in candidates)
            latest=[prior for stamp,prior in candidates if stamp==newest]
            if any(prior!=latest[0] for prior in latest):raise MigrationError('QA_HISTORY_BASELINE_CONFLICT')
            return latest[0]
        with sqlite_source(source_path) as source:
            summary=source_summary(source)
            initial=transfer(connection,source,present,source_identity,legacy_baseline=legacy_baseline)
            report={'database':DATABASE,'migration':'qa_history','ddl_executed':False,
                    'source_retained':True,'source':summary,'tables_verified':len(present),**initial}
            metadata=query(connection,"SELECT value FROM "+table('xj2_qa_meta')+" WHERE `key`='created_at'",one=True) if 'xj2_qa_meta' in present else None
            required=len(present)!=len(SCHEMA) or initial['missing_rows'] or initial['unmarked_rows'] or metadata is None
            if not apply:
                return {**report,'status':'MIGRATION_REQUIRED' if required else 'ALREADY_APPLIED'}
            folder.mkdir(parents=True,exist_ok=True,mode=0o700)
            if folder.stat().st_mode & 0o077:
                raise MigrationError('QA_HISTORY_JOURNAL_PERMISSIONS')
            if not (folder/'schema-before.json').exists():
                atomic_json(folder/'schema-before.json',{name:query(connection,'SHOW CREATE TABLE '+table(name),one=True) for name in present})
            if source is not None:
                retain_backup(source,folder,summary)
            record={'database_identity':identity,'ddl_sha256':ddl_hash,'status':'STARTED',
                    'source':summary,'steps':dict(prior.get('steps',{})) if prior else {}}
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
                transferred=transfer(connection,source,present,source_identity,apply=True,legacy_baseline=legacy_baseline)
                if not query(connection,"SELECT value FROM "+table('xj2_qa_meta')+" WHERE `key`='created_at'",one=True):
                    write(connection,"INSERT INTO "+table('xj2_qa_meta')+" (`key`,value) VALUES('created_at',%s)",(time.time(),))
                verified=transfer(connection,source,present,source_identity)
                if verified['missing_rows'] or verified['unmarked_rows'] or verified['verified_rows']!=summary['counts']:
                    raise MigrationError('QA_HISTORY_IMPORT_COUNT_MISMATCH')
                connection.commit()
            except Exception:
                connection.rollback();record['status']='IMPORT_NOT_CONFIRMED';atomic_json(state,record)
                raise
            record.update(status='VERIFIED',verified_rows=verified['verified_rows'],source_retained=True)
            atomic_json(state,record)
            return {**report,**verified,'tables_verified':len(present),'rows_inserted':transferred['missing_rows'],
                    'write_privileges_verified':True,'status':'MIGRATION_VERIFIED' if required else 'ALREADY_APPLIED'}

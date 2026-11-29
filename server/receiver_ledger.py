"""Collector-side durable command execution boundary shared by OSS and mail.

Only receive() accepts network bytes. execute()/cancel()/reconcile() are trusted
internal calls after Codec verification. A durable pending claim precedes the
non-transactional native action; uncertain claims are never blindly executed.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from functools import wraps
import hashlib
import base64
import json
import math
import os
import re
from pathlib import Path
import sqlite3
import time
import threading
import uuid

from relay.protocol import (Binding, Codec, EnvelopeRejected, ProtocolError, RESET_FIELDS, canonical, digest,
                            result, validate_command, validate_session_reset)


class ContextShapeError(ProtocolError):
    """Immutable context parameters cannot become valid by waiting."""


class ReplicaExpired(ProtocolError):
    """A locally owned data replica has reached its original deadline."""


@contextmanager
def _ledger_transaction(path):
    """接收和传输账本都在正常退出时提交，中断时回滚并释放连接。"""
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA synchronous=FULL')
    try:
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


_replica_locks = threading.local()


@dataclass(frozen=True)
class _ReplicaIdentity:
    """Public local-ledger identity, with no signing or decryption capability."""
    owner_user_id: str
    workbench_id: str
    account_uid: str
    channel: str


def _replica_locked(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._replicas.lock():
            return method(self, *args, **kwargs)
    return call


class _ReplicaBodies:
    """Fixed-ledger deadline evidence; no discovery, scheduling or default TTL."""
    def __init__(self, path, binding, scope):
        self.path, self.binding, self.scope = Path(path).absolute(), binding, scope
        self.files = tuple((p, p.stat().st_dev, p.stat().st_ino)
                           for p in (self.path, *self.path.parents))
        self._retention_active = False

    def has_policy(self, db):
        # Metadata belongs to this exact owner/scope, not every user of the DB.
        for table in ('replica_policy', 'replica_deadline', 'replica_scan'):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                if db.execute(f'SELECT 1 FROM {table} WHERE scope=? AND owner=? LIMIT 1',
                              (self.scope, self.binding.owner_user_id)).fetchone():return True
        return False

    @contextmanager
    def lock(self):
        # Re-enter only within this thread, including a second instance for the
        # same file. Other threads/processes still take the existing OS lock.
        key = (str(self.path), self.binding.workbench_id,
               self.binding.account_uid, self.binding.channel)
        held = getattr(_replica_locks, 'held', None) if getattr(_replica_locks, 'pid', None)==os.getpid() else None
        if held is None:
            held = _replica_locks.held = set()
            _replica_locks.pid = os.getpid()
        if key in held:
            yield
            return
        with account_lock(self.path, self.binding):
            active = self._retention_active
            if not active:
                db = sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True, timeout=30)
                try:active = self.has_policy(db)
                finally:db.close()
            if active:
                self.check_path()
                self._retention_active = True
            held.add(key)
            try:yield
            finally:held.remove(key)

    def validate(self, instance, owner_scope, now, limit):
        if instance.scope != self.scope or instance.binding != self.binding or Path(instance.path).absolute() != self.path:
            raise ProtocolError('REPLICA_OWNER_SCOPE_MISMATCH')
        self.validate_scope(owner_scope, now, limit)

    def owner_scope(self):
        return dict(owner='qtrade-local', scope=self.scope, owner_user_id=self.binding.owner_user_id,
                    workbench_id=self.binding.workbench_id, account_uid=self.binding.account_uid,
                    channel=self.binding.channel)

    def validate_scope(self, owner_scope, now, limit):
        if owner_scope != self.owner_scope():
            raise ProtocolError('REPLICA_OWNER_SCOPE_MISMATCH')
        self.check_path()
        if type(now) not in (int, float) or not math.isfinite(now) or type(limit) is not int or not 1 <= limit <= 10000:
            raise ValueError('REPLICA_SCRUB_ARGUMENT_INVALID')

    def check_path(self):
        for path, device, inode in self.files:
            stat = path.lstat()
            if path.is_symlink() or (stat.st_dev, stat.st_ino) != (device, inode):
                raise ProtocolError('REPLICA_PATH_IDENTITY_CHANGED')

    @staticmethod
    def validate_deadlines(source_deadlines):
        if not isinstance(source_deadlines, dict):raise ValueError('REPLICA_DEADLINES_INVALID')
        from relay.protocol import token
        for source, deadline in source_deadlines.items():
            if not isinstance(source, str) or ':' not in source:raise ValueError('REPLICA_SOURCE_INVALID')
            kind, identity = source.split(':', 1)
            if kind not in ('event', 'command', 'manifest'):raise ValueError('REPLICA_SOURCE_INVALID')
            token(identity)
            if type(deadline) not in (int, float) or not math.isfinite(deadline) or deadline <= 0:
                raise ValueError('REPLICA_DEADLINE_INVALID')

    def register(self, db, source_deadlines, now):
        self.validate_deadlines(source_deadlines)
        db.execute('''CREATE TABLE IF NOT EXISTS replica_deadline(
            scope TEXT,owner TEXT,source TEXT,deadline REAL,retired INTEGER,
            PRIMARY KEY(scope,owner,source))''')
        db.execute('''CREATE TABLE IF NOT EXISTS replica_scan(
            scope TEXT,owner TEXT,table_name TEXT,position INTEGER,
            PRIMARY KEY(scope,owner,table_name))''')
        db.execute('''CREATE TABLE IF NOT EXISTS replica_policy(
            scope TEXT,owner TEXT,identity TEXT NOT NULL,PRIMARY KEY(scope,owner))''')
        db.execute('''CREATE TABLE IF NOT EXISTS replica_provenance(
            scope TEXT,owner TEXT,table_name TEXT,row_id INTEGER,body_digest TEXT NOT NULL,source TEXT NOT NULL,
            PRIMARY KEY(scope,owner,table_name,row_id))''')
        identity = canonical(self.owner_scope()).decode()
        old = db.execute('SELECT identity FROM replica_policy WHERE scope=? AND owner=?',
                         (self.scope,self.binding.owner_user_id)).fetchone()
        if old and old[0] != identity:raise ProtocolError('REPLICA_OWNER_SCOPE_MISMATCH')
        db.execute('INSERT OR IGNORE INTO replica_policy VALUES(?,?,?)',
                   (self.scope,self.binding.owner_user_id,identity))
        self.register_deadlines(db,source_deadlines,now)
        self.retire_media(db,now)

    def register_deadlines(self, db, source_deadlines, now):
        """Update only existing deadline metadata in the caller's transaction."""
        self.validate_deadlines(source_deadlines)
        for source, deadline in source_deadlines.items():
            db.execute('''INSERT INTO replica_deadline VALUES(?,?,?,?,?)
                ON CONFLICT(scope,owner,source) DO UPDATE SET
                deadline=MIN(deadline,excluded.deadline),retired=MAX(retired,excluded.retired)''',
                (self.scope,self.binding.owner_user_id,source,deadline,int(deadline <= now)))
        db.execute('UPDATE replica_deadline SET retired=1 WHERE scope=? AND owner=? AND deadline<=?',
                   (self.scope,self.binding.owner_user_id,now))

    @staticmethod
    def body_digest(raw):
        return hashlib.sha256(raw.encode('utf-8') if isinstance(raw,str) else bytes(raw)).hexdigest()

    def record(self, db, table, row_id, raw, source):
        """Called only by validated write paths, in the body's own transaction."""
        if source is None or not raw or not self.has_policy(db):return
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='replica_provenance'").fetchone():return
        db.execute('''INSERT INTO replica_provenance VALUES(?,?,?,?,?,?)
            ON CONFLICT(scope,owner,table_name,row_id) DO UPDATE SET
            body_digest=excluded.body_digest,source=excluded.source''',
            (self.scope,self.binding.owner_user_id,table,row_id,self.body_digest(raw),source))
        if isinstance(raw,str):self.record_media(db,source,json.loads(raw))

    def proven_source(self, db, table, row_id, raw):
        row = db.execute('SELECT body_digest,source FROM replica_provenance '
            'WHERE scope=? AND owner=? AND table_name=? AND row_id=?',
            (self.scope,self.binding.owner_user_id,table,row_id)).fetchone()
        return row['source'] if row and row['body_digest']==self.body_digest(raw) else None

    @staticmethod
    def media_schema(db):
        # Local lifetime metadata only. No bytes, credentials or wire fields.
        db.execute('''CREATE TABLE IF NOT EXISTS replica_media_generation(
            scope TEXT,owner TEXT,generation TEXT,deadline REAL,retired INTEGER,
            PRIMARY KEY(scope,owner,generation))''')
        db.execute('''CREATE TABLE IF NOT EXISTS replica_media_ref(
            scope TEXT,owner TEXT,reference_id TEXT,source TEXT,target_kind TEXT,target_id TEXT,
            generation TEXT,sha256 TEXT,retired INTEGER,
            PRIMARY KEY(scope,owner,reference_id))''')
        db.execute('''CREATE TABLE IF NOT EXISTS replica_media_body(
            scope TEXT,owner TEXT,source TEXT,hashes TEXT,
            PRIMARY KEY(scope,owner,source))''')

    def register_media(self, db, references, now):
        fields = ('source','target_kind','target_id','media_id','first_seen_ms','ready_ms','sha256')
        prepared = []
        from relay.protocol import token
        for ref in references:
            if not isinstance(ref,dict) or set(ref) != {*fields,'media_deadline_ms'}:
                raise ProtocolError('REPLICA_MEDIA_REFERENCE_INVALID')
            if (not isinstance(ref['source'],str) or not ref['source'].startswith('event:')
                    or ref['target_kind'] not in ('event','manifest')):
                raise ProtocolError('REPLICA_MEDIA_REFERENCE_INVALID')
            token(ref['source'][6:]); token(ref['target_id'])
            if (any(type(ref[k]) is not int or ref[k]<=0 for k in
                    ('media_id','first_seen_ms','ready_ms','media_deadline_ms'))
                    or ref['first_seen_ms']>ref['ready_ms']
                    or ref['ready_ms']>ref['media_deadline_ms']
                    or ref['ready_ms']>now*1000
                    or not isinstance(ref['sha256'],str)
                    or not re.fullmatch('[0-9a-f]{64}',ref['sha256'])
                    or (ref['target_kind']=='event' and ref['source']!='event:'+ref['target_id'])):
                raise ProtocolError('REPLICA_MEDIA_REFERENCE_INVALID')
            source = self.deadline(db,ref['source'])
            if source is None:raise ProtocolError('REPLICA_MEDIA_SOURCE_MISSING')
            required=self.media_requirements(db,ref['target_kind']+':'+ref['target_id'])
            if required and ref['sha256'] not in required:raise ProtocolError('REPLICA_MEDIA_BODY_MISMATCH')
            reference_id = 'mr-'+digest([self.scope,self.binding.owner_user_id,*(ref[k] for k in fields)])
            generation = digest([ref[k] for k in ('media_id','first_seen_ms','ready_ms','sha256')])
            prepared.append((ref,reference_id,generation,source))
        # Validate the whole batch before creating or changing any metadata.
        self.media_schema(db)
        owner = (self.scope,self.binding.owner_user_id)
        for ref,reference_id,generation,source in prepared:
            deadline = (ref['media_deadline_ms']+1)/1000
            db.execute('''INSERT INTO replica_media_generation VALUES(?,?,?,?,?)
                ON CONFLICT(scope,owner,generation) DO UPDATE SET
                deadline=MIN(deadline,excluded.deadline),retired=MAX(retired,excluded.retired)''',
                (*owner,generation,deadline,int(deadline<=now)))
            db.execute('''INSERT INTO replica_media_ref VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(scope,owner,reference_id) DO NOTHING''',
                (*owner,reference_id,ref['source'],ref['target_kind'],ref['target_id'],generation,
                 ref['sha256'],int(bool(source['retired'] or source['deadline']<=now))))
        self.retire_media(db,now)
        results = []
        for ref,reference_id,_,_ in prepared:
            row = next(r for r in self.media_refs(db,ref['target_kind']+':'+ref['target_id']) if r['reference_id']==reference_id)
            results.append(dict(reference_id=reference_id,live=self.media_live(row,now),
                                effective_deadline_s=min(row['deadline'],row['source_deadline'])))
        return results

    def retire_media(self, db, now):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='replica_media_ref'").fetchone():return
        owner=(self.scope,self.binding.owner_user_id)
        db.execute('UPDATE replica_media_generation SET retired=1 WHERE scope=? AND owner=? AND deadline<=?',(*owner,now))
        db.execute('''UPDATE replica_media_ref SET retired=1 WHERE scope=? AND owner=? AND
            (EXISTS (SELECT 1 FROM replica_media_generation g WHERE g.scope=replica_media_ref.scope
                AND g.owner=replica_media_ref.owner AND g.generation=replica_media_ref.generation AND g.retired=1)
             OR EXISTS (SELECT 1 FROM replica_deadline d WHERE d.scope=replica_media_ref.scope
                AND d.owner=replica_media_ref.owner AND d.source=replica_media_ref.source AND (d.retired=1 OR d.deadline<=?)))''',
            (*owner,now))

    def media_refs(self, db, source):
        if not source or not db.execute("SELECT 1 FROM sqlite_master WHERE name='replica_media_ref'").fetchone():return []
        kind,identity = source.split(':',1)
        return db.execute('''SELECT r.*,g.deadline,g.retired AS generation_retired,
            d.deadline AS source_deadline,d.retired AS source_retired
            FROM replica_media_ref r JOIN replica_media_generation g
              ON g.scope=r.scope AND g.owner=r.owner AND g.generation=r.generation
            JOIN replica_deadline d ON d.scope=r.scope AND d.owner=r.owner AND d.source=r.source
            WHERE r.scope=? AND r.owner=? AND r.target_kind=? AND r.target_id=?''',
            (self.scope,self.binding.owner_user_id,kind,identity)).fetchall()

    @staticmethod
    def media_live(row, now):
        return not (row['retired'] or row['generation_retired'] or row['source_retired']
                    or min(row['deadline'],row['source_deadline'])<=now)

    @staticmethod
    def media_hashes(data, *, verify=False):
        payload = data.get('payload',data)
        if payload.get('op') in ('media_chunk','capture_media_chunk'):
            items = ([{'sha256':payload.get('sha256'),'content_base64':payload['data']}]
                     if 'data' in payload else [])
        else:items = [item for item in payload.get('attachments',[]) if 'content_base64' in item]
        hashes = []
        for item in items:
            sha = item.get('sha256')
            if not isinstance(sha,str) or not re.fullmatch('[0-9a-f]{64}',sha):
                if verify:raise ProtocolError('REPLICA_MEDIA_DIGEST_INVALID')
                continue
            if verify:
                try:raw=base64.b64decode(item['content_base64'],validate=True)
                except (ValueError,TypeError):raise ProtocolError('REPLICA_MEDIA_BYTES_INVALID') from None
                # A chunk carries the complete object's digest, not its own.
                if payload.get('op') not in ('media_chunk','capture_media_chunk') or payload.get('chunks')==1:
                    if hashlib.sha256(raw).hexdigest()!=sha:raise ProtocolError('REPLICA_MEDIA_DIGEST_INVALID')
            hashes.append(sha)
        return sorted(set(hashes))

    def record_media(self, db, source, data):
        # Only authenticated writers call this; references never certify bytes.
        if source is None or not self.has_policy(db):return
        hashes = self.media_hashes(data)
        if not hashes:return
        self.media_schema(db)
        db.execute('INSERT OR IGNORE INTO replica_media_body VALUES(?,?,?,?)',
                   (self.scope,self.binding.owner_user_id,source,canonical(hashes).decode()))

    def media_requirements(self, db, source):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='replica_media_body'").fetchone():return []
        row=db.execute('SELECT hashes FROM replica_media_body WHERE scope=? AND owner=? AND source=?',
                       (self.scope,self.binding.owner_user_id,source)).fetchone()
        return json.loads(row[0]) if row else []

    def media_blocked(self, db, source, now):
        refs = self.media_refs(db,source)
        if not refs:return False
        required = self.media_requirements(db,source)
        live = {r['sha256'] for r in refs if self.media_live(r,now)}
        return not required or not set(required)<=live

    def media_missing(self, db, source, data):
        if not self.media_refs(db,source):return False
        required=self.media_requirements(db,source)
        return not required or not set(required)<=set(self.media_hashes(data))

    def adopt_media(self, db, table, row_id, raw, source):
        # Upgrade only from an existing exact, authenticated plaintext proof.
        # A ref list cannot establish the complete contents of a legacy body.
        if (self.media_refs(db,source) and not self.media_requirements(db,source)
                and self.proven_source(db,table,row_id,raw)==source):
            self.record_media(db,source,json.loads(raw))

    def restore_media_data(self, db, table, row_id, raw, source, data, now):
        """Caller checks the original full hash; this checks the retained body."""
        previous=json.loads(raw)
        if not self.media_missing(db,source,previous):return None
        if self.proven_source(db,table,row_id,raw)!=source:
            raise ProtocolError('REPLICA_MEDIA_PROVENANCE_REQUIRED')
        if self.source_blocked(db,source,now):raise ReplicaExpired('REPLICA_BODY_EXPIRED')
        self.validate_media(db,source,data,(),now)
        if self.media_stub(previous)!=self.media_stub(data):
            raise ProtocolError('REPLICA_MEDIA_ORIGINAL_BODY_MISMATCH')
        return canonical(data).decode()

    def validate_media(self, db, source, data, selected, now):
        refs = self.media_refs(db,source)
        if not refs and not selected:return
        if not isinstance(selected,tuple) or any(not isinstance(r,str) for r in selected):
            raise ProtocolError('REPLICA_MEDIA_REFERENCE_INVALID')
        required = self.media_hashes(data,verify=True)
        original = self.media_requirements(db,source)
        if not required or (original and required!=original):raise ProtocolError('REPLICA_MEDIA_BODY_MISMATCH')
        candidates = [r for r in refs if not selected or r['reference_id'] in selected]
        if selected and {r['reference_id'] for r in candidates}!=set(selected):
            raise ProtocolError('REPLICA_MEDIA_REFERENCE_INVALID')
        if (selected and any(not self.media_live(r,now) for r in candidates)
                or not set(required)<={r['sha256'] for r in candidates if self.media_live(r,now)}):
            raise ReplicaExpired('REPLICA_MEDIA_EXPIRED')

    @staticmethod
    def media_stub(data):
        value = dict(data)
        if isinstance(value.get('payload'),dict):value['payload']=_ReplicaBodies.media_stub(value['payload'])
        if value.get('op') in ('media_chunk','capture_media_chunk'):value.pop('data',None)
        if isinstance(value.get('attachments'),list):
            value['attachments']=[{k:v for k,v in item.items() if k!='content_base64'} for item in value['attachments']]
        return value

    def scrub_one(self, db, table, column, row, source, data, now, limit, counts):
        if column!='blob':self.adopt_media(db,table,row['replica_rowid'],row[column],source)
        if self.media_refs(db,source) and not self.media_requirements(db,source):
            counts['unverified']+=1;return
        media_expired = self.media_blocked(db,source,now)
        if self.deadline(db, source) is None and not self.media_refs(db,source):
            if source is not None:counts['unverified']+=1
            return
        if not self.blocked(db,source,now):return
        if counts['scrubbed']>=limit:
            counts['deferred']+=1;return
        value = None if column=='blob' else canonical(
            self.media_stub(data) if media_expired and not self.source_blocked(db,source,now) else self.stub(data)).decode()
        if value==row[column]:return
        db.execute(f'UPDATE {table} SET {column}=? WHERE scope=? AND rowid=?',
                   (value,self.scope,row['replica_rowid']))
        counts['scrubbed']+=1
        if column!='blob':self.record(db,table,row['replica_rowid'],value,source)

    def deadline(self, db, source):
        if not self._retention_active and not self.has_policy(db):return None
        self.check_path()
        if not db.in_transaction:self._retention_active = True
        location=db.execute('PRAGMA database_list').fetchone()[2]
        if Path(location).absolute()!=self.path:raise ProtocolError('REPLICA_PATH_IDENTITY_CHANGED')
        if source is None or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='replica_deadline'").fetchone():
            return None
        return db.execute('SELECT deadline,retired FROM replica_deadline WHERE scope=? AND owner=? AND source=?',
                          (self.scope,self.binding.owner_user_id,source)).fetchone()

    def source_blocked(self, db, source, now):
        row = self.deadline(db, source)
        return bool(row and (row['retired'] or row['deadline'] <= now))

    def blocked(self, db, source, now):
        return self.source_blocked(db,source,now) or self.media_blocked(db,source,now)

    def live_sql(self, db, source_expression, now, *, body_expression=None):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='replica_deadline'").fetchone():return '1', ()
        predicate=f'''NOT EXISTS (SELECT 1 FROM replica_deadline d WHERE d.scope=? AND d.owner=?
                    AND d.source=({source_expression}) AND (d.retired=1 OR d.deadline<=?))'''
        if body_expression and db.execute("SELECT 1 FROM sqlite_master WHERE name='replica_media_ref'").fetchone():
            # Connection-local read-only predicate, evaluated by WHERE before
            # ORDER/LIMIT. Reuse the same owner/ref/body rules as the readers.
            def media_live(source, raw):
                return not self.media_blocked(db,source,now) and not self.media_missing(db,source,json.loads(raw))
            db.create_function('replica_media_live',2,media_live)
            predicate+=f' AND replica_media_live(({source_expression}),{body_expression})'
        return predicate,(self.scope,self.binding.owner_user_id,now)

    @staticmethod
    def source_sql(column):
        kind=f"json_extract({column},'$.kind')"
        identity=f"json_extract({column},'$.message_id')"
        return f'''CASE WHEN {kind}='event' THEN 'event:'||{identity}
            WHEN {kind} IN ('command','cancel','query') THEN 'command:'||json_extract({column},'$.command_id')
            WHEN {kind} IN ('catalog','contacts') OR ({kind}='manifest' AND
                json_extract({column},'$.payload.op') IN ('history','native_media','media_chunk',
                'capture_fact','capture_media','capture_media_chunk','directory','organization')) THEN 'manifest:'||{identity} END'''

    @staticmethod
    def source(data):
        kind = data.get('kind')
        if kind == 'event':return 'event:' + data['message_id']
        if kind in ('command', 'cancel', 'query'):return 'command:' + data['command_id']
        if kind in ('catalog', 'contacts'):return 'manifest:' + data['message_id']
        if kind == 'manifest' and data.get('payload', {}).get('op') in (
                'history','native_media','media_chunk','capture_fact','capture_media',
                'capture_media_chunk','directory','organization'):
            return 'manifest:' + data['message_id']
        return None

    @staticmethod
    def stub(data):
        # Keep only the structure consumed by identity/control readers. Original
        # hashes remain in their columns; a stub must never be signed/published.
        keys = {'version','namespace','kind','op','contract','message_id','owner_user_id',
                'workbench_id','account_uid','channel','command_id','event_id','peer_id',
                'content_hash','payload_hash','control_version','created_at','expires_at',
                'transport','transport_replay','source_seq','occurred_at','ext_msg_id',
                'source_message_id','source_command_id','direction','dir','role','type',
                'context_id','context_version','account_epoch','business_version',
                'source_watermark','receiver_fence_id','receiver_fence_version',
                'manual_fence_id','manual_fence_version'}
        value = {key:item for key,item in data.items() if key in keys}
        if isinstance(data.get('payload'), dict):value['payload'] = _ReplicaBodies.stub(data['payload'])
        value['_replica_expired'] = True
        return value

    def require_policy(self, db, owner_scope):
        policy = db.execute('SELECT identity FROM replica_policy WHERE scope=? AND owner=?',
                            (self.scope, self.binding.owner_user_id)).fetchone()
        if policy is None or policy[0] != canonical(owner_scope).decode():
            raise ProtocolError('REPLICA_OWNER_SCOPE_MISMATCH')

    def body_rows(self, db, *, publication, limit):
        # 在线和离线沿用相同的逐表游标和顺序；每个调用方仍单独核验正文的来源。
        columns = (('tx_event','data'), ('tx_message','data'), ('tx_publication','data'),
                   ('tx_packet','blob'), ('ip_delivery','blob'), ('fg_download','blob')) if publication else (
                   ('rx_command','command_json'), ('rx_deferred','data'))
        for table, column in columns:
            for row in self.scan(db, table, column, limit):
                yield table, column, row

    def scan(self, db, table, column, limit):
        # Tables/columns are fixed literals supplied by the two ledger owners.
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone():return []
        limit=min(limit,200)
        old=db.execute('SELECT position FROM replica_scan WHERE scope=? AND owner=? AND table_name=?',
                       (self.scope,self.binding.owner_user_id,table)).fetchone()
        position=old[0] if old else 0
        sql=f'SELECT rowid AS replica_rowid,* FROM {table} WHERE scope=? AND rowid>? AND {column} IS NOT NULL ORDER BY rowid LIMIT ?'
        if column!='blob':sql=sql.replace('ORDER BY',f"AND COALESCE(json_extract({column},'$._replica_expired'),0)=0 ORDER BY")
        rows=db.execute(sql,(self.scope,position,limit)).fetchall()
        if position and len(rows)<limit:
            # Spend the remaining bounded budget on the earlier rows too: a
            # newly appended source must not hide an older expiring media body.
            wrapped=sql.replace('rowid>?','rowid>? AND rowid<=?')
            rows+=db.execute(wrapped,(self.scope,0,position,limit-len(rows))).fetchall()
        if rows:
            db.execute('INSERT INTO replica_scan VALUES(?,?,?,?) ON CONFLICT(scope,owner,table_name) DO UPDATE SET position=excluded.position',
                       (self.scope,self.binding.owner_user_id,table,rows[-1]['replica_rowid']))
        return rows


@contextmanager
def account_lock(path, binding: Binding, *, blocking=True):
    lock_dir = Path(path).with_name(Path(path).name + '.locks')
    lock_dir.mkdir(parents=True, exist_ok=True)
    # OS file locks are released on process death, unlike a guessed lease.
    identity=f'{binding.workbench_id}|{binding.account_uid}'
    if getattr(binding,'channel','qidian')!='qidian':identity+='|'+binding.channel
    name = hashlib.sha256(identity.encode()).hexdigest()
    with (lock_dir / (name + '.lock')).open('a+b') as stream:
        if os.name == 'nt':
            import msvcrt
            if stream.seek(0,os.SEEK_END)==0:stream.write(b'0');stream.flush()
            stream.seek(0)
            try:msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
            except OSError:
                if not blocking:raise BlockingIOError('account execution in progress') from None
                raise
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        try:
            yield
        finally:
            if os.name == 'nt':
                stream.seek(0); msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


class ReceiverLedger:
    def __init__(self, path, binding: Binding, *, clock=time.time):
        self.path, self.binding, self.clock = Path(path), binding, clock
        self.control_gate = None
        self.instance_id = uuid.uuid4().hex
        identity=[binding.workbench_id,binding.account_uid]
        if getattr(binding,'channel','qidian')!='qidian':identity.append(binding.channel)
        self.scope = 'xunjia:'+digest(identity)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_dir = self.path.with_name(self.path.name + '.locks')
        self.lock_dir.mkdir(exist_ok=True)
        with self._db() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS rx_context (scope TEXT PRIMARY KEY, context_id TEXT NOT NULL, version INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS rx_command (
                scope TEXT NOT NULL, command_id TEXT NOT NULL, fingerprint TEXT NOT NULL, command_json TEXT NOT NULL,
                status TEXT NOT NULL, evidence TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY(scope,command_id));
            CREATE TABLE IF NOT EXISTS rx_tombstone (
                scope TEXT NOT NULL, command_id TEXT NOT NULL, fingerprint TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY(scope,command_id));
            CREATE TABLE IF NOT EXISTS rx_audit (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, command_id TEXT NOT NULL,
                status TEXT NOT NULL, evidence TEXT NOT NULL, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS rx_source (scope TEXT NOT NULL,source TEXT NOT NULL,fingerprint TEXT NOT NULL,reason TEXT NOT NULL,created REAL NOT NULL,PRIMARY KEY(scope,source,fingerprint));
            CREATE TABLE IF NOT EXISTS rx_native (scope TEXT NOT NULL,native_id TEXT NOT NULL,peer_id TEXT NOT NULL,command_id TEXT NOT NULL,PRIMARY KEY(scope,native_id));
            CREATE TABLE IF NOT EXISTS rx_control (scope TEXT NOT NULL, peer_id TEXT NOT NULL, min_version INTEGER NOT NULL, PRIMARY KEY(scope,peer_id));
            CREATE TABLE IF NOT EXISTS rx_deferred (scope TEXT NOT NULL,event_id TEXT NOT NULL,peer_id TEXT NOT NULL,data TEXT NOT NULL,instance TEXT NOT NULL,deadline REAL NOT NULL,state TEXT NOT NULL,PRIMARY KEY(scope,event_id));
            CREATE TABLE IF NOT EXISTS rx_replica_owner (scope TEXT,event_id TEXT,owner TEXT,fingerprint TEXT,PRIMARY KEY(scope,event_id));
            CREATE TABLE IF NOT EXISTS rx_manual_fence (scope TEXT NOT NULL,peer_id TEXT NOT NULL,fence_id TEXT NOT NULL,version INTEGER NOT NULL,PRIMARY KEY(scope,peer_id));
            CREATE TABLE IF NOT EXISTS rx_event_fence (scope TEXT NOT NULL,event_id TEXT NOT NULL,fence_id TEXT NOT NULL,version INTEGER NOT NULL,PRIMARY KEY(scope,event_id));
            CREATE TABLE IF NOT EXISTS rx_inbound_event (scope TEXT NOT NULL,event_id TEXT NOT NULL,peer_id TEXT NOT NULL,source_seq INTEGER,PRIMARY KEY(scope,event_id));
            CREATE TABLE IF NOT EXISTS rx_reset (scope TEXT NOT NULL,reset_id TEXT NOT NULL,
                request_hash TEXT NOT NULL,request_json TEXT NOT NULL,expected_epoch INTEGER NOT NULL,
                account_epoch INTEGER NOT NULL,state TEXT NOT NULL,snapshot_json TEXT,
                updated REAL NOT NULL,PRIMARY KEY(scope,reset_id),UNIQUE(scope,account_epoch));
            ''')
        self._replicas = _ReplicaBodies(self.path, binding, self.scope)

    @_replica_locked
    def scrub_replica_bodies(self, *, owner_scope, source_deadlines, now, limit):
        self._replicas.validate(self, owner_scope, now, limit)
        counts=dict(scrubbed=0, deferred=0, unverified=0)
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            self._replicas.register(db, source_deadlines, now)
            for table, column, row in self._replicas.body_rows(db, publication=False, limit=limit):
                data=json.loads(row[column])
                if data.get('_replica_expired'):continue
                if table=='rx_command':
                    owned=all(data.get(key, 'qidian' if key=='channel' else None)==getattr(self.binding,key)
                              for key in ('owner_user_id','workbench_id','account_uid','channel'))
                    source='command:'+row['command_id']
                else:
                    owner=db.execute('SELECT owner FROM rx_replica_owner WHERE scope=? AND event_id=?',
                                     (self.scope,row['event_id'])).fetchone()
                    owned=owner is not None and owner['owner']==self.binding.owner_user_id
                    source='event:'+row['event_id']
                if not owned:
                    counts['unverified']+=1;continue
                self._replicas.scrub_one(db,table,column,row,source,data,now,limit,counts)
        self._replicas._retention_active = True
        return counts

    @contextmanager
    def _db(self):
        with _ledger_transaction(self.path) as db:
            yield db

    def _account_lock(self):
        return self._replicas.lock()

    def _latest_reset(self, db):
        return db.execute('SELECT * FROM rx_reset WHERE scope=? ORDER BY account_epoch DESC LIMIT 1',
                          (self.scope,)).fetchone()

    def _reset_is_active(self, db, row):
        if row is None:return False
        context=db.execute('SELECT context_id FROM rx_context WHERE scope=?',(self.scope,)).fetchone()
        return context is None or json.loads(row['request_json']).get('context_id')==context['context_id']

    def activate_context(self, context_id, version, *, published_source_highwater=0):
        from relay.protocol import token
        try:
            token(context_id)
        except EnvelopeRejected as exc:
            raise ContextShapeError(str(exc)) from None
        if type(version) is not int or version < 1:
            raise ContextShapeError('CONTEXT_VERSION_INVALID')
        if version > int((self.clock()+60)*1000000):
            raise ProtocolError('CONTEXT_VERSION_INVALID')
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            old=db.execute('SELECT * FROM rx_context WHERE scope=?',(self.scope,)).fetchone()
            if old and (version < old['version'] or version == old['version'] and context_id != old['context_id']):
                raise ProtocolError('CONTEXT_SUPERSEDED')
            db.execute('INSERT INTO rx_context VALUES(?,?,?) ON CONFLICT(scope) DO UPDATE SET context_id=excluded.context_id,version=excluded.version',
                       (self.scope,context_id,version))
            changed=old is None or old['context_id']!=context_id
            if changed:
                # Tombstones reject old execution while full command bodies,
                # native outcomes and audit/reset history remain available.
                db.execute('INSERT OR IGNORE INTO rx_tombstone SELECT scope,command_id,fingerprint,? FROM rx_command WHERE scope=?',(self.clock(),self.scope))
            latest=self._latest_reset(db)
            epoch=latest['account_epoch'] if latest else 0
            snap=self._reset_snapshot(db,{'account_epoch':epoch},published_source_highwater,0)
        return {'context_id':context_id,'context_version':version,'account_epoch':epoch,
                'peers':snap['peers'],'source_highwater':snap['published_source_highwater']}

    def account_epoch(self):
        with self._db() as db:
            row = self._latest_reset(db)
            return row['account_epoch'] if row else 0

    def _epoch_permitted(self, db, command):
        context=db.execute("SELECT context_id FROM rx_context WHERE scope=?",(self.scope,)).fetchone()
        if context and command.get("context_id") != context["context_id"]:return False
        row = self._latest_reset(db)
        epoch = row['account_epoch'] if row else 0
        return command.get('account_epoch', 0) == epoch and (not self._reset_is_active(db,row) or row['state'] == 'complete')

    def reset_status(self, reset_id=None):
        with self._db() as db:
            row = (self._latest_reset(db) if reset_id is None else
                   db.execute('SELECT * FROM rx_reset WHERE scope=? AND reset_id=?',
                              (self.scope, reset_id)).fetchone())
        if row is None:
            return None
        request = json.loads(row['request_json'])
        snapshot = json.loads(row['snapshot_json']) if row['snapshot_json'] else None
        return {**self._reset_ack(request, row['state'], snapshot,
                                 'SESSION_RESET_' + row['state'].upper()),
                'state': row['state'], 'updated_at': row['updated']}

    def pending_session_resets(self):
        with self._db() as db:
            rows = db.execute("SELECT request_json FROM rx_reset WHERE scope=? AND state!='complete' ORDER BY account_epoch",
                              (self.scope,)).fetchall()
            return [json.loads(row['request_json']) for row in rows if self._reset_is_active(db,row)]

    @staticmethod
    def _reset_ack(request, phase, snapshot, code):
        return {**{key: request[key] for key in (*RESET_FIELDS, 'request_hash')},
                **({'context_id':request['context_id']} if 'context_id' in request else {}),
                'phase': phase, 'snapshot': snapshot,
                'snapshot_hash': digest(snapshot) if snapshot is not None else '', 'code': code}

    def _reset_snapshot(self, db, request, highwater, running):
        peers = {}
        def peer(key):
            return peers.setdefault(key, {'source_watermark': 0, 'receiver_fence_id': '',
                                          'receiver_fence_version': 0, 'min_control_version': 1})
        inbound = db.execute('SELECT peer_id,source_seq FROM rx_inbound_event WHERE scope=?', (self.scope,)).fetchall()
        for row in inbound:
            entry = peer(row['peer_id'])
            if row['source_seq'] is not None:
                entry['source_watermark'] = max(entry['source_watermark'], row['source_seq'])
        for row in db.execute('SELECT peer_id,fence_id,version FROM rx_manual_fence WHERE scope=?', (self.scope,)):
            peer(row['peer_id']).update(receiver_fence_id=row['fence_id'], receiver_fence_version=row['version'])
        for row in db.execute('SELECT peer_id,min_version FROM rx_control WHERE scope=?', (self.scope,)):
            peer(row['peer_id'])['min_control_version'] = row['min_version']
        unresolved = []
        for row in db.execute('SELECT command_id,command_json,status FROM rx_command WHERE scope=?', (self.scope,)):
            command = json.loads(row['command_json'])
            peer(command['peer_id'])
            if row['status'] in ('unknown', 'pending', 'held'):
                unresolved.append({'command_id': row['command_id'], 'peer_id': command['peer_id'],
                                   'account_epoch': command.get('account_epoch', 0), 'status': row['status']})
        highwater = highwater() if callable(highwater) else highwater
        if type(highwater) is not int or highwater < 0:
            raise ProtocolError('SESSION_RESET_SOURCE_HIGHWATER_INVALID')
        if any(item['source_watermark'] > highwater for item in peers.values()):
            raise ProtocolError('SESSION_RESET_SOURCE_HIGHWATER_BEHIND')
        return {'account_epoch': request['account_epoch'], 'snapshot_at': self.clock(),
                'published_source_highwater': highwater, 'peers': peers, 'unresolved_history': unresolved,
                'old_native_tasks_running': int(running),
                'pending_inbound_count': sum(row['source_seq'] is None for row in inbound),
                'pending_echo_count': db.execute("SELECT COUNT(*) FROM rx_deferred WHERE scope=? AND state!='published'",
                                                 (self.scope,)).fetchone()[0]}

    def session_reset(self, payload, *, native_quiescent=None, published_source_highwater=0):
        """Install the account barrier before waiting; never invent native outcomes."""
        validate_session_reset(payload, self.binding)
        with self._db() as context_db:
            context=context_db.execute('SELECT context_id FROM rx_context WHERE scope=?',(self.scope,)).fetchone()
            if context and payload.get('context_id')!=context['context_id']:raise ProtocolError('SESSION_RESET_CONTEXT_RETIRED')
        request = {**{key: payload[key] for key in (*RESET_FIELDS, 'request_hash')},
                   **({'context_id':payload['context_id']} if 'context_id' in payload else {}),'phase': 'request'}
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT * FROM rx_reset WHERE scope=? AND reset_id=?',
                             (self.scope, payload['reset_id'])).fetchone()
            if old and old['request_hash'] != payload['request_hash']:
                return self._reset_ack(request, 'blocked', None, 'SESSION_RESET_ID_CONFLICT')
            if old is None:
                if payload['phase'] != 'request':
                    return self._reset_ack(request, 'blocked', None, 'SESSION_RESET_REQUEST_NOT_FOUND')
                latest = self._latest_reset(db)
                current = latest['account_epoch'] if latest else 0
                if self._reset_is_active(db,latest) and latest['state'] != 'complete':
                    return self._reset_ack(request, 'blocked', None, 'SESSION_RESET_IN_PROGRESS')
                if current != payload['expected_account_epoch']:
                    return self._reset_ack(request, 'blocked', None, 'SESSION_RESET_EPOCH_CONFLICT')
                db.execute('INSERT INTO rx_reset VALUES(?,?,?,?,?,?,?,?,?)',
                           (self.scope, request['reset_id'], request['request_hash'], canonical(request).decode(),
                            request['expected_account_epoch'], request['account_epoch'], 'waiting_native', None, self.clock()))
                old = db.execute('SELECT * FROM rx_reset WHERE scope=? AND reset_id=?',
                                 (self.scope, request['reset_id'])).fetchone()
            snapshot = json.loads(old['snapshot_json']) if old['snapshot_json'] else None
            if payload['phase'] == 'applied':
                if old['state'] not in ('barrier_ready', 'complete') or snapshot is None:
                    return self._reset_ack(request, 'blocked', None, 'SESSION_RESET_BARRIER_NOT_READY')
                if payload['snapshot_hash'] != digest(snapshot):
                    return self._reset_ack(request, 'blocked', None, 'SESSION_RESET_SNAPSHOT_CONFLICT')
                db.execute("UPDATE rx_reset SET state='complete',updated=? WHERE scope=? AND reset_id=?",
                           (self.clock(), self.scope, request['reset_id']))
                return self._reset_ack(request, 'complete', snapshot, 'SESSION_RESET_COMPLETE')
            if old['state'] in ('barrier_ready', 'complete'):
                return self._reset_ack(request, old['state'], snapshot, 'SESSION_RESET_' + old['state'].upper())
        if not callable(native_quiescent):
            return self._reset_ack(request, 'blocked', None, 'SESSION_RESET_NATIVE_QUIESCENCE_UNAVAILABLE')
        try:
            # A timed-out native future can still run after execute() released
            # this lock. Both the OS lock and the actual future must be quiet.
            with account_lock(self.path, self.binding, blocking=False):
                try:
                    quiet = native_quiescent()
                except Exception:
                    return self._reset_ack(request, 'blocked', None, 'SESSION_RESET_NATIVE_QUIESCENCE_UNAVAILABLE')
                if type(quiet) is not bool:
                    return self._reset_ack(request, 'blocked', None, 'SESSION_RESET_NATIVE_QUIESCENCE_UNAVAILABLE')
                with self._db() as db:
                    db.execute('BEGIN IMMEDIATE')
                    old = db.execute('SELECT * FROM rx_reset WHERE scope=? AND reset_id=?',
                                     (self.scope, request['reset_id'])).fetchone()
                    if old['state'] in ('barrier_ready', 'complete'):
                        return self._reset_ack(request, old['state'], json.loads(old['snapshot_json']),
                                               'SESSION_RESET_' + old['state'].upper())
                    snapshot = self._reset_snapshot(db, request, published_source_highwater, not quiet)
                    phase = ('barrier_ready' if quiet and not snapshot['pending_inbound_count']
                             and not snapshot['pending_echo_count'] else 'waiting_native')
                    db.execute('UPDATE rx_reset SET state=?,snapshot_json=?,updated=? WHERE scope=? AND reset_id=?',
                               (phase, canonical(snapshot).decode() if phase == 'barrier_ready' else None,
                                self.clock(), self.scope, request['reset_id']))
                    return self._reset_ack(request, phase, snapshot, 'SESSION_RESET_' + phase.upper())
        except BlockingIOError:
            with self._db() as db:
                db.execute('BEGIN')
                snapshot = self._reset_snapshot(db, request, published_source_highwater, True)
            return self._reset_ack(request, 'waiting_native', snapshot, 'SESSION_RESET_WAITING_NATIVE')

    def _fingerprint(self, command):
        validate_command(command, self.binding)
        # Arrival route and volatile sender state do not change execution identity.
        return digest({k: v for k, v in command.items() if k not in ('transport', 'status', 'created_at')})

    @staticmethod
    def _check(row, fingerprint):
        if row and row['fingerprint'] != fingerprint:
            raise ProtocolError('同一命令ID与原正文或身份冲突')

    def _result(self,db,command,status,evidence):
        value=result(command,'pending' if status=='held' else status,evidence)
        native=db.execute('SELECT native_id FROM rx_native WHERE scope=? AND command_id=? AND peer_id=?',(self.scope,command['command_id'],command['peer_id'])).fetchone()
        if native:value['native_id']=native['native_id']
        return value

    def _record(self, db, command, fingerprint, status, evidence):
        cid = command['command_id']
        stored=self._replicas.stub(command) if self._replicas.blocked(db,'command:'+cid,self.clock()) else command
        db.execute('''INSERT INTO rx_command VALUES(?,?,?,?,?,?,?) ON CONFLICT(scope,command_id)
                    DO UPDATE SET status=excluded.status,evidence=excluded.evidence,updated=excluded.updated''',
                   (self.scope, cid, fingerprint, canonical(stored).decode(), status, evidence, self.clock()))
        row = db.execute('SELECT rowid,command_json FROM rx_command WHERE scope=? AND command_id=?',
                         (self.scope,cid)).fetchone()
        self._replicas.record(db,'rx_command',row[0],row[1],'command:'+cid)
        db.execute('INSERT INTO rx_audit(scope,command_id,status,evidence,created) VALUES(?,?,?,?,?)', (self.scope, cid, status, evidence, self.clock()))
        return self._result(db,command,status,evidence)

    def _native_mapping(self, db, command, outcome):
        native_id = outcome.get('native_id') if isinstance(outcome, dict) else None
        if outcome.get('status') != 'sent' or native_id is None:
            return
        if not isinstance(native_id,str) or not native_id or len(native_id)>512 or '\x00' in native_id:
            raise ProtocolError('原生出站ID无效')
        old=db.execute('SELECT command_id,peer_id FROM rx_native WHERE scope=? AND native_id=?',(self.scope,native_id)).fetchone()
        if old and (old['command_id']!=command['command_id'] or old['peer_id']!=command['peer_id']):
            raise ProtocolError('同一原生出站ID关联了不同命令')
        db.execute('INSERT OR IGNORE INTO rx_native VALUES(?,?,?,?)',(self.scope,native_id,command['peer_id'],command['command_id']))

    def command_for_native(self,native_id:str,peer_id:str):
        """Exact native ID + peer mapping, scoped by this fixed account; never text/time."""
        with self._db() as db:
            row=db.execute('SELECT n.command_id,c.command_json FROM rx_native n JOIN rx_command c ON n.scope=c.scope AND n.command_id=c.command_id WHERE n.scope=? AND n.native_id=? AND n.peer_id=?',(self.scope,native_id,peer_id)).fetchone()
        return row['command_id'] if row and json.loads(row['command_json']).get('owner_user_id')==self.binding.owner_user_id else None

    def source_done(self, source: str, fingerprint: str):
        with self._db() as db:
            return db.execute('SELECT 1 FROM rx_source WHERE scope=? AND source=? AND fingerprint=?',(self.scope,source,fingerprint)).fetchone() is not None

    def mark_source(self, source: str, fingerprint: str, *, reason='receipt-queued'):
        with self._db() as db:
            db.execute('INSERT OR IGNORE INTO rx_source VALUES(?,?,?,?,?)',(self.scope,source,fingerprint,reason,self.clock()))

    def _peer_commands(self, db, peer):
        latest = self._latest_reset(db)
        epoch = latest['account_epoch'] if latest else 0
        context=db.execute('SELECT context_id FROM rx_context WHERE scope=?',(self.scope,)).fetchone()
        return [(row,json.loads(row['command_json'])) for row in db.execute('SELECT * FROM rx_command WHERE scope=?',(self.scope,))
                if json.loads(row['command_json'])['peer_id']==peer and json.loads(row['command_json']).get('account_epoch',0)==epoch
                and (context is None or json.loads(row['command_json']).get('context_id')==context['context_id'])]

    def _manual_barrier(self, db, peer, event_id):
        old=db.execute('SELECT 1 FROM rx_event_fence WHERE scope=? AND event_id=?',(self.scope,event_id)).fetchone()
        if old:return
        current=db.execute('SELECT version FROM rx_manual_fence WHERE scope=? AND peer_id=?',(self.scope,peer)).fetchone()
        fence_version=current['version']+1 if current else 1
        fence_id='manual-'+digest([self.scope,peer,event_id])
        db.execute('INSERT INTO rx_event_fence VALUES(?,?,?,?)',(self.scope,event_id,fence_id,fence_version))
        db.execute('INSERT INTO rx_manual_fence VALUES(?,?,?,?) ON CONFLICT(scope,peer_id) DO UPDATE SET fence_id=excluded.fence_id,version=excluded.version',(self.scope,peer,fence_id,fence_version))
        version=max((command['control_version'] for _,command in self._peer_commands(db,peer)),default=0)+1
        db.execute('INSERT INTO rx_control VALUES(?,?,?) ON CONFLICT(scope,peer_id) DO UPDATE SET min_version=MAX(min_version,excluded.min_version)',(self.scope,peer,version))

    def event_control(self,event_id):
        with self._db() as db:
            row=db.execute('SELECT fence_id,version FROM rx_event_fence WHERE scope=? AND event_id=?',(self.scope,event_id)).fetchone()
        return {'manual_fence_id':row['fence_id'],'manual_fence_version':row['version']} if row else {}

    def frozen_out(self, event_id):
        """Read the existing native fact; never synthesize or relax stage_out."""
        with self._db() as db:
            row=db.execute('SELECT data FROM rx_deferred WHERE scope=? AND event_id=?',
                           (self.scope,event_id)).fetchone()
            if row is None:
                raise ProtocolError('NATIVE_FROZEN_FACT_UNAVAILABLE')
            data=json.loads(row['data'])
            if self._replicas.blocked(db,'event:'+event_id,self.clock()):
                raise ProtocolError('NATIVE_FROZEN_FACT_UNAVAILABLE')
            owner=db.execute('SELECT fingerprint FROM rx_replica_owner WHERE scope=? AND event_id=?',
                             (self.scope,event_id)).fetchone()
            if owner and owner['fingerprint']!=digest({k:v for k,v in data.items() if k!='source_command_id'}):
                raise ProtocolError('NATIVE_FROZEN_FACT_UNAVAILABLE')
            return data

    def stage_out(self, data, wait_seconds):
        """Freeze a native out classification; pending rows hold subsequent auto sends."""
        # Native send may await this echo on another thread while holding the
        # execution lock. Serialize with scrub via the SQLite transaction only.
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            old=db.execute('SELECT rowid,* FROM rx_deferred WHERE scope=? AND event_id=?',(self.scope,data['event_id'])).fetchone()
            fact_hash=digest({k:v for k,v in data.items() if k!='source_command_id'})
            owner=db.execute('SELECT * FROM rx_replica_owner WHERE scope=? AND event_id=?',(self.scope,data['event_id'])).fetchone()
            if owner and owner['fingerprint']!=fact_hash:raise ProtocolError('同一原生事件事实冲突')
            source='event:'+data['event_id']
            if old:self._replicas.adopt_media(db,'rx_deferred',old['rowid'],old['data'],source)
            else:self._replicas.record_media(db,source,data)
            if self._replicas.blocked(db,'event:'+data['event_id'],self.clock()):
                return old['state'] if old else 'expired'
            if old:
                candidate=dict(data); previous=json.loads(old['data'])
                candidate.pop('source_command_id',None)
                if 'source_command_id' in previous:candidate['source_command_id']=previous['source_command_id']
                if owner:
                    restored=self._replicas.restore_media_data(db,'rx_deferred',old['rowid'],old['data'],source,candidate,self.clock())
                    if restored is not None:
                        db.execute('UPDATE rx_deferred SET data=? WHERE scope=? AND event_id=?',(restored,self.scope,data['event_id']))
                        self._replicas.record(db,'rx_deferred',old['rowid'],restored,source)
                        return old['state']
                original=json.loads(old['data']); supplied=dict(data)
                original.pop('source_command_id',None);supplied.pop('source_command_id',None)
                if original!=supplied:raise ProtocolError('同一原生事件事实冲突')
                return old['state']
            human=data.get('role')=='human'
            active=any(row['status'] in ('pending','unknown') for row,_ in self._peer_commands(db,data['peer_id']))
            state='waiting' if active and not human and not data.get('source_command_id') else 'ready'
            if human:data.pop('source_command_id',None)
            if state=='ready' and not data.get('source_command_id'):
                self._manual_barrier(db,data['peer_id'],data['event_id'])
            db.execute('INSERT INTO rx_deferred VALUES(?,?,?,?,?,?,?)',(self.scope,data['event_id'],data['peer_id'],canonical(data).decode(),self.instance_id,self.clock()+wait_seconds,state))
            db.execute('INSERT INTO rx_replica_owner VALUES(?,?,?,?)',(self.scope,data['event_id'],self.binding.owner_user_id,fact_hash))
            row = db.execute('SELECT rowid,data FROM rx_deferred WHERE scope=? AND event_id=?',
                             (self.scope,data['event_id'])).fetchone()
            self._replicas.record(db,'rx_deferred',row[0],row[1],'event:'+data['event_id'])
            return state

    def deferred_ready(self):
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            rows=db.execute("SELECT * FROM rx_deferred WHERE scope=? AND state!='published' ORDER BY rowid",(self.scope,)).fetchall()
            ready=[]
            for row in rows:
                if self._replicas.blocked(db,'event:'+row['event_id'],self.clock()):continue
                data=json.loads(row['data'])
                if self._replicas.media_missing(db,'event:'+row['event_id'],data):continue
                if row['state']=='waiting':
                    native=data.get('ext_msg_id') or data.get('source_message_id')
                    mapped=db.execute('SELECT n.command_id,c.command_json FROM rx_native n JOIN rx_command c ON n.scope=c.scope AND n.command_id=c.command_id WHERE n.scope=? AND n.peer_id=? AND n.native_id=?',(self.scope,row['peer_id'],native)).fetchone()
                    if mapped and json.loads(mapped['command_json']).get('owner_user_id')!=self.binding.owner_user_id:mapped=None
                    expired=row['instance']!=self.instance_id or self.clock()>=row['deadline']
                    states={r['status'] for r,_ in self._peer_commands(db,row['peer_id'])}
                    if mapped:data['source_command_id']=mapped['command_id']
                    elif 'unknown' in states or 'pending' in states and not expired:continue
                    else:self._manual_barrier(db,row['peer_id'],row['event_id'])
                    db.execute("UPDATE rx_deferred SET data=?,state='ready' WHERE scope=? AND event_id=?",(canonical(data).decode(),self.scope,row['event_id']))
                ready.append(data)
            return ready

    def deferred_published(self, event_id):
        with self._db() as db:
            db.execute("UPDATE rx_deferred SET state='published' WHERE scope=? AND event_id=?",(self.scope,event_id))

    def _hold(self, db, command, fingerprint):
        row=db.execute('SELECT * FROM rx_command WHERE scope=? AND command_id=?',(self.scope,command['command_id'])).fetchone()
        self._check(row,fingerprint)
        if row and row['status']!='held':return None
        blocked=self._unexecuted_failure(db,command,fingerprint)
        if blocked:return blocked
        waiting=db.execute("SELECT 1 FROM rx_deferred WHERE scope=? AND peer_id=? AND state='waiting'",(self.scope,command['peer_id'])).fetchone()
        if waiting and command.get('kind')!='manual_send':
            self._record(db,command,fingerprint,'held','native-echo-classification-held')
            return result(command,'pending','native-echo-classification-held')
        return None

    def begin_inbound(self,event_id,peer_id):
        # Record native receipt BEFORE publication/network I/O; even an event
        # whose source journal write fails must block an obsolete auto reply.
        with self._db() as db:
            db.execute('INSERT OR IGNORE INTO rx_inbound_event(scope,event_id,peer_id,source_seq) VALUES(?,?,?,NULL)',(self.scope,event_id,peer_id))
            row=db.execute('SELECT peer_id FROM rx_inbound_event WHERE scope=? AND event_id=?',(self.scope,event_id)).fetchone()
            if row['peer_id']!=peer_id:raise ProtocolError('Native event cannot change counterparty')
    def finish_inbound_journal(self,event_id,peer_id,sequence):
        if type(sequence) is not int or sequence<1:raise ProtocolError('Invalid native source sequence')
        with self._db() as db:
            row=db.execute('SELECT * FROM rx_inbound_event WHERE scope=? AND event_id=?',(self.scope,event_id)).fetchone()
            if not row or row['peer_id']!=peer_id:raise ProtocolError('Native intake not registered')
            if row['source_seq'] is not None and row['source_seq']!=sequence:raise ProtocolError('Native source sequence changed')
            db.execute('UPDATE rx_inbound_event SET source_seq=? WHERE scope=? AND event_id=?',(sequence,self.scope,event_id))
    def _watermark_failure(self,db,command,fingerprint):
        if command.get('business_version')!='2.2' or command.get('kind')=='manual_send':return None
        expected=command.get('source_watermark')
        if type(expected) is not int or expected<0:raise ProtocolError('V2.2 command missing native-source watermark')
        pending=db.execute('SELECT 1 FROM rx_inbound_event WHERE scope=? AND peer_id=? AND source_seq IS NULL LIMIT 1',(self.scope,command['peer_id'])).fetchone()
        newest=db.execute('SELECT MAX(source_seq) AS n FROM rx_inbound_event WHERE scope=? AND peer_id=?',(self.scope,command['peer_id'])).fetchone()['n']
        if pending or newest is not None and newest>expected:
            return self._record(db,command,fingerprint,'cancelled','newer-native-message-awaiting-analysis')
        return None

    def _execution_gate(self, command):
        return self.control_gate(command) if self.control_gate else nullcontext(True)

    def permission(self, command):
        """Read-only guard for Bus/UI immediately before the native send action.

        execute() is waiting with the account file lock held, so this callback
        MUST NOT acquire that lock. No transaction spans the native action.
        A later race cannot be claimed atomically cancelled across OSS/IM.
        """
        fingerprint=self._fingerprint(command)
        with self._execution_gate(command) as allowed, self._db() as db:
            if not allowed:return False
            db.execute('BEGIN')
            if self._replicas.blocked(db,'command:'+command['command_id'],self.clock()):return False
            if not self._epoch_permitted(db, command):return False
            row=db.execute('SELECT * FROM rx_command WHERE scope=? AND command_id=?',(self.scope,command['command_id'])).fetchone()
            if not row or row['fingerprint']!=fingerprint or row['status']!='pending':return False
            if command['expires_at']<=self.clock():return False
            if db.execute('SELECT 1 FROM rx_tombstone WHERE scope=? AND command_id=?',(self.scope,command['command_id'])).fetchone():return False
            control=db.execute('SELECT min_version FROM rx_control WHERE scope=? AND peer_id=?',(self.scope,command['peer_id'])).fetchone()
            if control and command['control_version']<control['min_version']:return False
            fence=db.execute('SELECT fence_id,version FROM rx_manual_fence WHERE scope=? AND peer_id=?',(self.scope,command['peer_id'])).fetchone()
            if fence and (command.get('receiver_fence_id')!=fence['fence_id'] or command.get('receiver_fence_version')!=fence['version']):return False
            if command.get('kind')!='manual_send' and db.execute("SELECT 1 FROM rx_deferred WHERE scope=? AND peer_id=? AND state='waiting' LIMIT 1",(self.scope,command['peer_id'])).fetchone():return False
            if command.get('business_version')=='2.2' and command.get('kind')!='manual_send':
                pending=db.execute('SELECT 1 FROM rx_inbound_event WHERE scope=? AND peer_id=? AND source_seq IS NULL LIMIT 1',(self.scope,command['peer_id'])).fetchone()
                newest=db.execute('SELECT MAX(source_seq) AS n FROM rx_inbound_event WHERE scope=? AND peer_id=?',(self.scope,command['peer_id'])).fetchone()['n']
                expected=command.get('source_watermark')
                if type(expected) is not int or pending or newest is not None and newest>expected:return False
            return True
    def _unexecuted_failure(self,db,command,fingerprint):
        """Only call for absent/held records: a native claim cannot be disproved by expiry."""
        tomb=db.execute('SELECT * FROM rx_tombstone WHERE scope=? AND command_id=?',(self.scope,command['command_id'])).fetchone()
        self._check(tomb,fingerprint)
        control=db.execute('SELECT min_version FROM rx_control WHERE scope=? AND peer_id=?',(self.scope,command['peer_id'])).fetchone()
        fence=db.execute('SELECT fence_id,version FROM rx_manual_fence WHERE scope=? AND peer_id=?',(self.scope,command['peer_id'])).fetchone()
        evidence=None
        if not self._epoch_permitted(db, command):evidence='account-epoch-not-active'
        elif tomb:evidence='durable-cancellation-tombstone'
        elif control and command['control_version']<control['min_version']:evidence='stale-control-version'
        elif fence and (command.get('receiver_fence_id')!=fence['fence_id'] or command.get('receiver_fence_version')!=fence['version']):evidence='manual-fence-not-observed'
        if evidence:return self._record(db,command,fingerprint,'cancelled',evidence)
        watermark=self._watermark_failure(db,command,fingerprint)
        if watermark:return watermark
        if self._replicas.blocked(db,'command:'+command['command_id'],self.clock()):
            return self._record(db,command,fingerprint,'failed','replica-body-expired-before-execution')
        if command['expires_at']<=self.clock():return self._record(db,command,fingerprint,'failed','command-expired-before-execution')
        return None

    def execute(self, command: dict, native_send):
        fingerprint = self._fingerprint(command)
        # This preflight must not wait behind an in-flight native callback.
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            held=self._hold(db,command,fingerprint)
            if held:return held
        with self._account_lock():
            with self._execution_gate(command) as allowed, self._db() as db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute('SELECT * FROM rx_command WHERE scope=? AND command_id=?', (self.scope, command['command_id'])).fetchone()
                tomb = db.execute('SELECT * FROM rx_tombstone WHERE scope=? AND command_id=?', (self.scope, command['command_id'])).fetchone()
                self._check(row, fingerprint); self._check(tomb, fingerprint)
                if row and row['status']!='held':
                    if row['status'] in ('sent', 'failed', 'cancelled', 'unknown'):
                        return self._result(db,command,row['status'],row['evidence'])
                    return self._record(db, command, fingerprint, 'unknown', 'durable-pending-requires-reconciliation')
                if not self._epoch_permitted(db, command):
                    return self._record(db, command, fingerprint, 'cancelled', 'account-epoch-not-active')
                control = db.execute('SELECT min_version FROM rx_control WHERE scope=? AND peer_id=?', (self.scope,command['peer_id'])).fetchone()
                if control and command['control_version'] < control['min_version']:
                    return self._record(db, command, fingerprint, 'cancelled', 'stale-control-version')
                if tomb:
                    return self._record(db, command, fingerprint, 'cancelled', 'durable-cancellation-tombstone')
                if not allowed:
                    # Let the bridge commit the controlling record and then
                    # retry this unclaimed source without invoking native IM.
                    return result(command,'pending','local-control-awaiting-application')
                if command['expires_at'] <= self.clock():
                    return self._record(db, command, fingerprint, 'failed', 'command-expired-before-execution')
                held=self._hold(db,command,fingerprint)
                if held:return held
                watermark=self._watermark_failure(db,command,fingerprint)
                if watermark:return watermark
                self._record(db, command, fingerprint, 'pending', 'native-execution-claimed')
            try:
                outcome = native_send(dict(command))
                status = outcome.get('status') if isinstance(outcome, dict) else None
                evidence = outcome.get('evidence') if isinstance(outcome, dict) else None
                if status not in ('sent', 'failed', 'cancelled', 'unknown') or not isinstance(evidence, str) or not evidence:
                    status, evidence = 'unknown', 'native-result-without-execution-evidence'
            except Exception:
                outcome = {}
                status, evidence = 'unknown', 'native-call-outcome-unknown'
            with self._db() as db:
                db.execute('BEGIN IMMEDIATE')
                if status=='sent' and isinstance(outcome,dict):self._native_mapping(db,command,outcome)
                return self._record(db, command, fingerprint, status, evidence)

    def _unclaimed_query(self, db, command, fingerprint):
        """Observe undelivered commands without creating a native execution claim."""
        tomb=db.execute('SELECT * FROM rx_tombstone WHERE scope=? AND command_id=?',(self.scope,command['command_id'])).fetchone()
        self._check(tomb,fingerprint)
        if not self._epoch_permitted(db,command):return result(command,'cancelled','account-epoch-not-active')
        if tomb:return result(command,'cancelled','durable-cancellation-tombstone')
        control=db.execute('SELECT min_version FROM rx_control WHERE scope=? AND peer_id=?',(self.scope,command['peer_id'])).fetchone()
        if control and command['control_version']<control['min_version']:
            return result(command,'cancelled','stale-control-version')
        fence=db.execute('SELECT fence_id,version FROM rx_manual_fence WHERE scope=? AND peer_id=?',(self.scope,command['peer_id'])).fetchone()
        if fence and (command.get('receiver_fence_id')!=fence['fence_id'] or command.get('receiver_fence_version')!=fence['version']):
            return result(command,'cancelled','manual-fence-not-observed')
        if command['expires_at']<=self.clock():return result(command,'failed','command-expired-before-execution')
        return result(command,'pending','awaiting-command-delivery')

    def reconcile(self, command: dict, native_reconcile):
        fingerprint = self._fingerprint(command)
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT * FROM rx_command WHERE scope=? AND command_id=?',(self.scope,command['command_id'])).fetchone()
            self._check(row,fingerprint)
            if row and self._replicas.blocked(db,'command:'+command['command_id'],self.clock()):
                status=row['status'] if row['status'] in ('sent','failed','cancelled','unknown') else 'unknown'
                return self._result(db,command,status,row['evidence'])
            if row is None:return self._unclaimed_query(db,command,fingerprint)
            if row and row['status']=='held':
                blocked=self._unexecuted_failure(db,command,fingerprint)
                return blocked or result(command,'pending','native-echo-classification-held')
        with self._account_lock():
            with self._db() as db:
                row = db.execute('SELECT * FROM rx_command WHERE scope=? AND command_id=?', (self.scope, command['command_id'])).fetchone()
                self._check(row, fingerprint)
                if row and self._replicas.blocked(db,'command:'+command['command_id'],self.clock()):
                    status=row['status'] if row['status'] in ('sent','failed','cancelled','unknown') else 'unknown'
                    return self._result(db,command,status,row['evidence'])
                if row is None:return self._unclaimed_query(db,command,fingerprint)
                if row and row['status'] in ('sent', 'failed', 'cancelled'):
                    return self._result(db,command,row['status'],row['evidence'])
            try:
                outcome = native_reconcile(dict(command))
            except Exception:
                outcome = None
            status, evidence = 'unknown', 'no-conclusive-native-evidence'
            if isinstance(outcome, dict) and outcome.get('status') in ('sent', 'failed', 'cancelled') and isinstance(outcome.get('evidence'), str) and outcome['evidence']:
                status, evidence = outcome['status'], outcome['evidence']
            with self._db() as db:
                db.execute('BEGIN IMMEDIATE')
                if status=='sent' and isinstance(outcome,dict):self._native_mapping(db,command,outcome)
                return self._record(db, command, fingerprint, status, evidence)

    def cancel(self, command: dict):
        fingerprint = self._fingerprint(command)
        try:
            with account_lock(self.path,self.binding,blocking=False):
                return self._cancel_record(command,fingerprint)
        except BlockingIOError:
            # The already-claimed native action cannot be interrupted. Persist the
            # tombstone now; return unknown, never an invented successful cancel.
            return self._cancel_record(command,fingerprint)

    def _cancel_record(self, command, fingerprint):
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM rx_command WHERE scope=? AND command_id=?', (self.scope, command['command_id'])).fetchone()
            tomb = db.execute('SELECT * FROM rx_tombstone WHERE scope=? AND command_id=?', (self.scope, command['command_id'])).fetchone()
            self._check(row, fingerprint); self._check(tomb, fingerprint)
            db.execute('INSERT OR IGNORE INTO rx_tombstone VALUES(?,?,?,?)', (self.scope, command['command_id'], fingerprint, self.clock()))
            if self._epoch_permitted(db, command):
                db.execute('INSERT INTO rx_control VALUES(?,?,?) ON CONFLICT(scope,peer_id) DO UPDATE SET min_version=MAX(min_version,excluded.min_version)', (self.scope, command['peer_id'], command['control_version']+1))
            if row and row['status'] in ('sent', 'failed', 'cancelled'):
                return self._result(db,command,row['status'],row['evidence'])
            if row and row['status']!='held':
                return self._record(db, command, fingerprint, 'unknown', 'cancellation-awaits-native-reconciliation')
            return self._record(db, command, fingerprint, 'cancelled', 'durable-cancellation-tombstone')

    def receive(self, blob: bytes, codec: Codec, native_send, native_reconcile):
        data = codec.unpack(blob)
        command = data['payload']
        if data['kind'] == 'command':
            return self.execute(command, native_send)
        if data['kind'] == 'cancel':
            return self.cancel(command)
        if data['kind'] == 'query':
            return self.reconcile(command, native_reconcile)
        raise ProtocolError('该入口只接受执行或控制信封')

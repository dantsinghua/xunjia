"""Authenticated, durable file-gateway transport core. No implicit failover.

The file gateway is implemented by FileGatewayTransport. Only ack() after the caller commits advances
transport cursors. A submission is never evidence that the native IM sent it.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

from .receiver_ledger import account_lock, ledger_transaction, ReplicaBodies, ReplicaIdentity, replica_locked, ReplicaExpired
from relay.protocol import (TRANSPORTS, Binding, Codec, EnvelopeNotReady, EnvelopeRejected, ProtocolError, canonical, digest, envelope,
                            result, token, validate_command, validate_session_reset)


class TransportUnavailable(RuntimeError):
    pass


def _retained_file(path, file_identity):
    try:
        if (not isinstance(file_identity,dict) or set(file_identity)!={'fsid','inode'}
                or any(type(v) is not int or v==0 for v in file_identity.values())):
            raise ProtocolError('REPLICA_PATH_IDENTITY_CHANGED')
        for part in (*reversed(path.parents),path):
            info=part.lstat()
            if (stat.S_ISLNK(info.st_mode) or
                    (part!=path and not stat.S_ISDIR(info.st_mode)) or
                    (part==path and (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1))):
                raise ProtocolError('REPLICA_PATH_IDENTITY_CHANGED')
        fsid=os.statvfs(path).f_fsid
        if type(fsid) is not int or fsid==0 or file_identity!={'fsid':fsid,'inode':info.st_ino}:
            raise ProtocolError('REPLICA_PATH_IDENTITY_CHANGED')
    except (OSError,AttributeError,NotImplementedError) as exc:
        raise ProtocolError('REPLICA_PATH_IDENTITY_UNVERIFIED') from exc


def _retained_ledger(path, owner_scope, file_identity, now, limit):
    """Read-only admission shared by metadata registration and body disposal."""
    fields={'owner','scope','owner_user_id','workbench_id','account_uid','channel'}
    if (not isinstance(owner_scope,dict) or set(owner_scope)!=fields
            or owner_scope['owner']!='qtrade-local' or owner_scope['channel'] not in ('qidian','wechat')
            or not isinstance(owner_scope['owner_user_id'],str) or not owner_scope['owner_user_id']
            or len(owner_scope['owner_user_id'])>160 or not owner_scope['owner_user_id'].isprintable()):
        raise ProtocolError('REPLICA_OWNER_SCOPE_MISMATCH')
    identity=ReplicaIdentity(owner_scope['owner_user_id'],token(owner_scope['workbench_id']),
                              token(owner_scope['account_uid']),owner_scope['channel'])
    path=Path(os.path.abspath(path))
    _retained_file(path,file_identity)
    db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=30)
    try:
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        publication='tx_packet' in tables
        if publication==('rx_command' in tables):raise ProtocolError('REPLICA_LEDGER_KIND_INVALID')
        parts=[identity.workbench_id,identity.account_uid]
        if publication:parts.insert(0,identity.owner_user_id)
        if identity.channel!='qidian':parts.append(identity.channel)
        scope='xunjia:'+digest(parts)
        replicas=ReplicaBodies(path,identity,scope)
        replicas.validate_scope(owner_scope,now,limit)
        if 'replica_policy' in tables:
            replicas.require_policy(db, owner_scope)
    finally:
        db.close()
    return path,replicas,publication,tables


@contextmanager
def _retained_write(path, replicas, owner_scope, file_identity):
    _retained_file(path,file_identity)
    db=sqlite3.connect(path.as_uri()+'?mode=rw',uri=True,timeout=30)
    db.row_factory=sqlite3.Row
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            _retained_file(path,file_identity)
            replicas.require_policy(db, owner_scope)
            yield db
            _retained_file(path,file_identity)
    finally:
        db.close()


@contextmanager
def _retained_metadata(path, owner_scope, file_identity, now, limit):
    path,replicas,_,tables=_retained_ledger(path,owner_scope,file_identity,now,limit)
    if 'replica_policy' not in tables:raise ProtocolError('REPLICA_RETENTION_NOT_OPTED_IN')
    if 'replica_deadline' not in tables:raise ProtocolError('REPLICA_RETENTION_NOT_INITIALIZED')
    # execute() releases its SQLite transaction before the native
    # callback. Metadata must never wait on that callback's owner lock.
    with _retained_write(path, replicas, owner_scope, file_identity) as db:
        yield db,replicas


def register_retained_deadlines(*, path, owner_scope, file_identity, source_deadlines, now):
    """Commit bounded deadline metadata without taking native execution ownership."""
    ReplicaBodies.validate_deadlines(source_deadlines)
    with _retained_metadata(path,owner_scope,file_identity,now,max(1,len(source_deadlines))) as (db,replicas):
        replicas.register_deadlines(db,source_deadlines,now)


def register_retained_media_refs(*, path, owner_scope, file_identity, references, now):
    """Register local source-backed acquisitions; never authenticate or move bytes."""
    if not isinstance(references,list) or len(references)>10000:
        raise ProtocolError('REPLICA_MEDIA_REFERENCE_INVALID')
    with _retained_metadata(path,owner_scope,file_identity,now,max(1,len(references))) as (db,replicas):
        return replicas.register_media(db,references,now)


def scrub_retained_replicas(*, path, owner_scope, file_identity, source_deadlines, now, limit):
    """Erase proven, opted-in local replicas without credentials or transport startup."""
    path,replicas,publication,tables=_retained_ledger(path,owner_scope,file_identity,now,limit)
    counts=dict(scrubbed=0,deferred=0,unverified=0)
    if 'replica_policy' not in tables:return counts
    if 'replica_provenance' not in tables:
        counts['unverified']=1;return counts
    with replicas.lock(), _retained_write(path, replicas, owner_scope, file_identity) as db:
        replicas.register(db,source_deadlines,now)
        for table, column, row in replicas.body_rows(db, publication=publication, limit=limit):
            raw=row[column]
            if not raw:continue
            source=replicas.proven_source(db,table,row['replica_rowid'],raw)
            if source is None:
                counts['unverified']+=1;continue
            data=None if column=='blob' else json.loads(raw)
            replicas.scrub_one(db,table,column,row,source,data,now,limit,counts)
    return counts


class _Store:
    def __init__(self, path, binding, *, clock=time.time):
        self.path, self.binding, self.clock = Path(path), binding, clock
        self.codec = Codec(binding, clock=clock)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        identity=[binding.owner_user_id,binding.workbench_id,binding.account_uid]
        if binding.channel != 'qidian':identity.append(binding.channel)
        self.scope = 'xunjia:'+digest(identity)
        with self.db() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS tx_packet(scope TEXT,id TEXT,fingerprint TEXT,blob BLOB,expires REAL,replay INTEGER DEFAULT 0,PRIMARY KEY(scope,id));
            CREATE TABLE IF NOT EXISTS tx_publication(scope TEXT,id TEXT,route TEXT,data TEXT,uploaded INTEGER DEFAULT 0,PRIMARY KEY(scope,id,route));
            CREATE TABLE IF NOT EXISTS tx_outbox(scope TEXT,id TEXT,op TEXT,route TEXT,fingerprint TEXT,status TEXT,evidence TEXT,created REAL,PRIMARY KEY(scope,id,op));
            CREATE TABLE IF NOT EXISTS tx_message(scope TEXT,kind TEXT,id TEXT,fingerprint TEXT,data TEXT,acked INTEGER DEFAULT 0,PRIMARY KEY(scope,kind,id));
            CREATE TABLE IF NOT EXISTS tx_source(token TEXT PRIMARY KEY,scope TEXT,stream TEXT,epoch TEXT,position INTEGER,kind TEXT,id TEXT,acked INTEGER,reason TEXT,UNIQUE(scope,stream,epoch,position));
            CREATE TABLE IF NOT EXISTS tx_cursor(scope TEXT,stream TEXT,epoch TEXT,position INTEGER,PRIMARY KEY(scope,stream,epoch));
            CREATE INDEX IF NOT EXISTS tx_pending_control ON tx_message(scope,kind,json_extract(data,'$.peer_id')) WHERE acked=0 AND kind IN ('cancel','session_reset');
            CREATE INDEX IF NOT EXISTS tx_pending_source ON tx_source(scope,stream,kind,id) WHERE acked=0;
            CREATE TABLE IF NOT EXISTS tx_event_route(scope TEXT,id TEXT,route TEXT,uploaded INTEGER DEFAULT 0,PRIMARY KEY(scope,id,route));
            CREATE TABLE IF NOT EXISTS tx_event(scope TEXT,id TEXT,seq INTEGER,original_hash TEXT,data TEXT,uploaded INTEGER DEFAULT 0,replay INTEGER DEFAULT 0,PRIMARY KEY(scope,id),UNIQUE(scope,seq));
            CREATE TABLE IF NOT EXISTS tx_event_control(scope TEXT,id TEXT,data TEXT,PRIMARY KEY(scope,id));
            ''')
        self._replicas = ReplicaBodies(self.path, binding, self.scope)

    def body_expired(self, data, db=None, *, now=None):
        if db is None:
            with self.db() as connection:return self.body_expired(data, connection, now=now)
        source=self._replicas.source(data)
        return (self._replicas.blocked(db,source,self.clock() if now is None else now)
                or self._replicas.media_missing(db,source,data))

    def blob_expired(self, blob, db=None):
        if db is None:
            with self.db() as connection:return self.blob_expired(blob, connection)
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='replica_deadline'").fetchone():return False
        if not db.execute('SELECT 1 FROM replica_deadline WHERE scope=? AND owner=? LIMIT 1',
                          (self.scope,self.binding.owner_user_id)).fetchone():return False
        data=self.codec._authenticated(bytes(blob))
        self.codec._validate(data, allow_expired=True)
        return self.body_expired(data, db)

    @replica_locked
    def scrub_replica_bodies(self, *, owner_scope, source_deadlines, now, limit):
        self._replicas.validate(self, owner_scope, now, limit)
        counts = dict(scrubbed=0, deferred=0, unverified=0)
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            self._replicas.register(db, source_deadlines, now)
            for table, column, row in self._replicas.body_rows(db, publication=True, limit=limit):
                raw=row[column]
                if not raw:continue
                if column == 'blob':
                    try:
                        data=self.codec._authenticated(bytes(raw))
                        self.codec._validate(data, allow_expired=True)
                    except (EnvelopeRejected, EnvelopeNotReady):
                        counts['unverified']+=1;continue
                    source=self._replicas.source(data)
                    self._replicas.record(db,table,row['replica_rowid'],raw,source)
                else:
                    data=json.loads(raw)
                    if data.get('_replica_expired'):continue
                    source='event:'+row['id'] if table=='tx_event' else self._replicas.source(data)
                self._replicas.scrub_one(db,table,column,row,source,data,now,limit,counts)
        self._replicas._retention_active = True
        return counts

    @contextmanager
    def db(self):
        with ledger_transaction(self.path) as db:
            yield db

    @replica_locked
    def packet(self, identity, data, codec, *, retained_media_refs=()):
        fingerprint = digest({k:v for k,v in data.items() if k not in ('created_at','expires_at','transport_replay')})
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            source=self._replicas.source(data)
            row = db.execute('SELECT rowid,* FROM tx_packet WHERE scope=? AND id=?',(self.scope,identity)).fetchone()
            if row and row['fingerprint']!=fingerprint:raise ProtocolError('同一信封ID内容冲突')
            prepared=self._record_packet_media(db,row,source,data,codec)
            if self.body_expired(data, db):raise ReplicaExpired('REPLICA_BODY_EXPIRED')
            self._replicas.validate_media(db,source,data,retained_media_refs,self.clock())
            if row:return self._existing_packet(db,row,identity,data,codec,retained_media_refs)
            blob = prepared if prepared is not None else codec.pack(data)
            db.execute('INSERT INTO tx_packet VALUES(?,?,?,?,?,?)',(self.scope,identity,fingerprint,blob,data['expires_at'],int(data.get('transport_replay') is True)))
            self._record_packet(db,identity,blob,data)
            return blob

    def _record_packet_media(self, db, row, source, data, codec):
        """Record media provenance before first packing; returns the new packed blob, if any."""
        if not self._replicas.media_refs(db,source) or self._replicas.media_requirements(db,source):return None
        if not row:
            prepared=codec.pack(data)
            self._replicas.record_media(db,source,data)
            return prepared
        if not row['blob'] or self._replicas.proven_source(db,'tx_packet',row['rowid'],row['blob'])!=source:
            raise ProtocolError('REPLICA_MEDIA_PROVENANCE_REQUIRED')
        verified=codec._authenticated(bytes(row['blob']))
        codec._validate(verified,allow_expired=True)
        self._replicas.record_media(db,source,verified)
        return None

    def _existing_packet(self, db, row, identity, data, codec, retained_media_refs):
        if self.media_restore_needed(db,identity,data):
            if not retained_media_refs:raise ReplicaExpired('REPLICA_MEDIA_REFERENCE_REQUIRED')
            return self._restore_media_packet(db,row,data,codec)
        blob=bytes(row['blob'])
        data=dict(data)
        expired=row['expires']<=codec.clock()
        if data['kind']=='event' and (expired or row['replay']):data['transport_replay']=True
        replay_upgrade=data['kind']=='event' and data.get('transport_replay') is True and not row['replay']
        if replay_upgrade or expired and data['kind'] in ('query','cancel','receipt','catalog','contacts','manifest','event'):
            blob=codec.pack(data)
            db.execute('UPDATE tx_packet SET blob=?,expires=?,replay=? WHERE scope=? AND id=?',(blob,data['expires_at'],int(data.get('transport_replay') is True),self.scope,identity))
        else:codec.unpack(blob)
        self._record_packet(db,identity,blob,data)
        return blob

    def media_restore_needed(self, db, identity, data):
        packet=db.execute('SELECT blob FROM tx_packet WHERE scope=? AND id=?',(self.scope,identity)).fetchone()
        if packet is None:return False
        if packet['blob'] is None:return True
        if not self._replicas.media_refs(db,self._replicas.source(data)):return False
        if data['kind']=='event':
            row=db.execute('SELECT data FROM tx_event WHERE scope=? AND id=?',(self.scope,data['message_id'])).fetchone()
            if row and self._replicas.media_missing(db,self._replicas.source(data),json.loads(row['data'])):return True
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='ip_delivery'").fetchone():
            row=db.execute('SELECT blob FROM ip_delivery WHERE scope=? AND id=?',(self.scope,data['message_id'])).fetchone()
            if row and row['blob'] is None:return True
        return False

    def _restore_media_packet(self, db, row, data, codec):
        # The original authenticated proof survives erasure. A ref alone is
        # never sufficient to claim a NULL/corrupt historical packet.
        source=self._replicas.source(data)
        def proven(table, saved):
            proof=db.execute('SELECT body_digest,source FROM replica_provenance WHERE scope=? AND owner=? AND table_name=? AND row_id=?',
                             (self.scope,self.binding.owner_user_id,table,saved['rowid'])).fetchone()
            if (proof is None or proof['source']!=source or
                    (saved['blob'] is not None and proof['body_digest']!=self._replicas.body_digest(saved['blob']))):
                raise ProtocolError('REPLICA_MEDIA_PROVENANCE_REQUIRED')
        saved=db.execute('SELECT rowid,* FROM tx_packet WHERE scope=? AND id=?',(self.scope,row['id'])).fetchone()
        proven('tx_packet',saved)
        delivery=None
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='ip_delivery'").fetchone():
            delivery=db.execute('SELECT rowid,* FROM ip_delivery WHERE scope=? AND id=?',(self.scope,data['message_id'])).fetchone()
        if delivery:
            from relay.institution_codec import retarget
            owner=getattr(getattr(codec,'wire_binding',None),'owner_user_id',self.binding.owner_user_id)
            wire=retarget(data,owner)
            fp=digest({k:v for k,v in wire.items() if k not in ('created_at','expires_at','transport_replay')})
            if delivery['fingerprint']!=fp:raise ProtocolError('PATH_DELIVERY_ID_CONFLICT')
            proven('ip_delivery',delivery)
        data=dict(data)
        if data['kind']=='event':
            event=db.execute('SELECT rowid,* FROM tx_event WHERE scope=? AND id=?',(self.scope,data['message_id'])).fetchone()
            payload=data['payload']
            if (event is None or event['seq']!=payload.get('source_seq')
                    or event['original_hash']!=digest({k:v for k,v in payload.items() if k!='source_seq'})
                    or self._replicas.proven_source(db,'tx_event',event['rowid'],event['data'])!=source
                    or self._replicas.media_stub(json.loads(event['data']))!=self._replicas.media_stub(payload)):
                raise ProtocolError('REPLICA_MEDIA_ORIGINAL_EVENT_MISMATCH')
            restored=self._replicas.restore_media_data(db,'tx_event',event['rowid'],event['data'],source,payload,self.clock())
            if restored is not None:
                db.execute('UPDATE tx_event SET data=? WHERE scope=? AND id=?',(restored,self.scope,data['message_id']))
            if row['replay'] or event['replay']:data['transport_replay']=True
        if saved['blob'] is not None:
            blob=bytes(saved['blob'])
            verified=codec._authenticated(blob);codec._validate(verified,allow_expired=True)
            if digest({k:v for k,v in verified.items() if k not in ('created_at','expires_at','transport_replay')})!=row['fingerprint']:
                raise ProtocolError('REPLICA_MEDIA_ORIGINAL_BODY_MISMATCH')
            if data.get('transport_replay') is True and verified.get('transport_replay') is not True:blob=codec.pack(data)
        else:blob=codec.pack(data)
        if saved['blob']!=blob:db.execute('UPDATE tx_packet SET blob=? WHERE scope=? AND id=?',(blob,self.scope,row['id']))
        if delivery and delivery['blob'] is None:
            db.execute('UPDATE ip_delivery SET blob=? WHERE scope=? AND id=?',(blob,self.scope,data['message_id']))
            self._replicas.record(db,'ip_delivery',delivery['rowid'],blob,source)
        self._record_packet(db,row['id'],blob,data)
        return blob

    def _record_packet(self, db, identity, blob, data):
        # packet() reached here only after real pack/unpack succeeded.
        source=self._replicas.source(data)
        row=db.execute('SELECT rowid FROM tx_packet WHERE scope=? AND id=?',(self.scope,identity)).fetchone()
        self._replicas.record(db,'tx_packet',row[0],blob,source)
        self._replicas.record_media(db,source,data)
        if data['kind']=='event':
            row=db.execute('SELECT rowid,data FROM tx_event WHERE scope=? AND id=?',
                           (self.scope,data['message_id'])).fetchone()
            if row and json.loads(row[1])==data['payload']:
                self._replicas.record(db,'tx_event',row[0],row[1],source)

    def claim(self, command, op, route, now):
        fp=digest({k:v for k,v in command.items() if k not in ('status','created_at')})
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT * FROM tx_outbox WHERE scope=? AND id=? AND op=?',(self.scope,command['command_id'],op)).fetchone()
            if row:
                if row['fingerprint']!=fp or row['route']!=route:
                    raise ProtocolError('已有命令不能换正文或静默换路')
                return result(command,row['status'],row['evidence'])
            if op == 'query':
                # Adopt every old bucket conservatively in the same claim transaction.
                # Even a pre-upload crash is not proof that another query is safe.
                legacy=db.execute("SELECT * FROM tx_outbox WHERE scope=? AND id=? AND op LIKE 'query:%' ORDER BY created",(self.scope,command['command_id'])).fetchall()
                if legacy:
                    if any(row['fingerprint']!=fp or row['route']!=route for row in legacy):
                        raise ProtocolError('已有命令不能换正文或静默换路')
                    previous=next((row for row in legacy if row['status']=='unknown'),legacy[-1])
                    db.execute('INSERT INTO tx_outbox VALUES(?,?,?,?,?,?,?,?)',
                        (self.scope,command['command_id'],op,route,fp,previous['status'],previous['evidence'],previous['created']))
                    return result(command,previous['status'],previous['evidence'])
            db.execute('INSERT INTO tx_outbox VALUES(?,?,?,?,?,?,?,?)',(self.scope,command['command_id'],op,route,fp,'pending','submission-claimed',now))
        return None

    def outcome(self, command, op, status, evidence):
        with self.db() as db:
            db.execute('UPDATE tx_outbox SET status=?,evidence=? WHERE scope=? AND id=? AND op=?',(status,evidence,self.scope,command['command_id'],op))
        return result(command,status,evidence)

    @replica_locked
    def message(self, data, db=None):
        if db is None:
            with self.db() as connection:
                return self.message(data,connection)
        kind, identity = data['kind'], data['message_id']
        fp=digest({k:v for k,v in data.items() if k not in ('created_at','expires_at','transport_replay')})
        old=db.execute('SELECT rowid,fingerprint,acked,data FROM tx_message WHERE scope=? AND kind=? AND id=?',(self.scope,kind,identity)).fetchone()
        if old and old['fingerprint']!=fp:
            raise EnvelopeRejected('同一消息身份内容冲突')
        source=self._replicas.source(data)
        self._replicas.record_media(db,source,data)
        if self.body_expired(data, db):
            data=(self._replicas.stub(data) if self._replicas.source_blocked(db,source,self.clock())
                  else self._replicas.media_stub(data))
        db.execute('INSERT OR IGNORE INTO tx_message(scope,kind,id,fingerprint,data) VALUES(?,?,?,?,?)',(self.scope,kind,identity,fp,canonical(data).decode()))
        if old:
            previous=json.loads(old['data'])
            candidate=dict(data)
            for key in ('created_at','expires_at','transport_replay'):
                candidate.pop(key,None)
                if key in previous:candidate[key]=previous[key]
            restored=self._replicas.restore_media_data(db,'tx_message',old['rowid'],old['data'],source,candidate,self.clock()) if not self.body_expired(data,db) else None
            if restored is not None:
                db.execute('UPDATE tx_message SET data=? WHERE scope=? AND kind=? AND id=?',(restored,self.scope,kind,identity))
                self._replicas.record(db,'tx_message',old['rowid'],restored,source)
                return bool(old['acked'])
            if previous.get('transport_replay') is True:data={**data,'transport_replay':True}
            replay_upgrade=data.get('transport_replay') is True and previous.get('transport_replay') is not True
            if replay_upgrade or data['created_at']>=previous['created_at'] and data['expires_at']>previous['expires_at']:
                db.execute('UPDATE tx_message SET data=? WHERE scope=? AND kind=? AND id=?',(canonical(data).decode(),self.scope,kind,identity))
        row=db.execute('SELECT rowid,data FROM tx_message WHERE scope=? AND kind=? AND id=?',
                       (self.scope,kind,identity)).fetchone()
        self._replicas.record(db,'tx_message',row[0],row[1],self._replicas.source(data))
        return bool(old and old['acked'])

    def cursor(self, stream, epoch):
        with self.db() as db:
            row=db.execute('SELECT position FROM tx_cursor WHERE scope=? AND stream=? AND epoch=?',(self.scope,stream,epoch)).fetchone()
            return row['position'] if row else 0

    def _advance(self, db, stream, epoch):
        rows=db.execute('SELECT position,acked FROM tx_source WHERE scope=? AND stream=? AND epoch=? ORDER BY position',(self.scope,stream,epoch)).fetchall()
        position=0
        for row in rows:
            if not row['acked']:break
            position=row['position']
        db.execute('INSERT INTO tx_cursor VALUES(?,?,?,?) ON CONFLICT(scope,stream,epoch) DO UPDATE SET position=MAX(position,excluded.position)',(self.scope,stream,epoch,position))

    @replica_locked
    def stage(self, stream, epoch, position, data=None, reason='', *, download_blob=None):
        source='src_'+hashlib.sha256(f'{self.scope}|{stream}|{epoch}|{position}'.encode()).hexdigest()
        # Only authenticated, durably staged controls participate in the
        # grant. This short lock is independent of download/network I/O.
        control = stream == 'file-gateway-collector' and data and data['kind'] in ('cancel','session_reset')
        with self.control_lock() if control else nullcontext(), self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            existing=db.execute('SELECT kind,id FROM tx_source WHERE token=?',(source,)).fetchone()
            if existing and data and (existing['kind']!=data['kind'] or existing['id']!=data['message_id']):raise EnvelopeRejected('同一源位置事件身份冲突')
            acked=self.message(data,db) if data else True
            db.execute('INSERT OR IGNORE INTO tx_source VALUES(?,?,?,?,?,?,?,?,?)',(source,self.scope,stream,epoch,position,data['kind'] if data else 'quarantine',data['message_id'] if data else '',int(acked),reason))
            self._advance(db,stream,epoch)
            if download_blob is not None and data is not None:
                row=db.execute('SELECT seq,blob FROM fg_download WHERE scope=? AND seq=?',
                               (self.scope,position)).fetchone()
                if row is None or row['blob']!=download_blob:
                    raise ProtocolError('REPLICA_PROVENANCE_CHANGED')
                self._replicas.record(db,'fg_download',row['seq'],row['blob'],self._replicas.source(data))
        return source

    def control_lock(self):
        return account_lock(str(self.path) + '.controls', self.binding)

    @contextmanager
    def execution_gate(self, command):
        # Keep intake and the receiver's local claim/final permission ordered,
        # even across processes and across the two separate SQLite files.
        with self.control_lock():
            with self.db() as db:
                rows = db.execute("""SELECT m.data FROM tx_message m
                    WHERE m.scope=? AND m.acked=0 AND m.kind IN ('cancel','session_reset')
                    AND (m.kind='session_reset' OR json_extract(m.data,'$.peer_id')=?)
                    AND EXISTS(SELECT 1 FROM tx_source s WHERE s.scope=m.scope
                      AND s.stream='file-gateway-collector' AND s.kind=m.kind AND s.id=m.id AND s.acked=0)""",
                    (self.scope, command['peer_id']))
                allowed = True
                for row in rows:
                    env = json.loads(row['data'])
                    if self.body_expired(env, db):
                        continue
                    control = env['payload']
                    if (env['kind'] == 'session_reset' or
                        control.get('context_id') == command.get('context_id') and
                        control.get('account_epoch', 0) == command.get('account_epoch', 0) and
                        control['control_version'] >= command['control_version']):
                        allowed = False
                        break
            yield allowed

    def pending(self, stream, *, limit=None, prioritize_control=False):
        order = "s.position"
        if stream == 'file-gateway-collector':
            order = "CASE m.kind WHEN 'session_reset' THEN 0 WHEN 'cancel' THEN 1 ELSE 2 END, s.position"
        elif prioritize_control:
            # Controls must be selected before the batch bound: an uncommitted
            # image can depend on a manifest received behind a full event batch.
            order = "(m.kind='event'), CASE WHEN m.kind='event' THEN json_extract(m.data,'$.payload.source_seq') END, s.position"
        query = f'''SELECT s.token,m.kind,m.id,m.data FROM tx_source s JOIN tx_message m
            ON s.scope=m.scope AND s.kind=m.kind AND s.id=m.id
            WHERE s.scope=? AND s.stream=? AND m.acked=0
            GROUP BY m.kind,m.id ORDER BY {order}'''
        parameters = [self.scope, stream]
        if limit is not None:
            query += " LIMIT ?"
            parameters.append(limit)
        with self.db() as db:
            live,args=self._replicas.live_sql(db, self._replicas.source_sql('m.data'), self.clock(),body_expression='m.data')
            query=query.replace('GROUP BY',f'AND {live} GROUP BY')
            parameters[2:2]=args
            rows=db.execute(query, parameters).fetchall()
            rows=[row for row in rows if not self.body_expired(json.loads(row['data']), db)]
        seen=set();out=[]
        for row in rows:
            key=(row['kind'],row['id'])
            if key in seen:continue
            seen.add(key);out.append({'source_token':row['token'],'kind':row['kind'],'envelope':json.loads(row['data'])})
        return out

    def ack(self, source, *, db=None, reason=''):
        if db is None:
            with self.db() as connection:
                connection.execute('BEGIN IMMEDIATE')
                return self.ack(source, db=connection, reason=reason)
        row=db.execute('SELECT * FROM tx_source WHERE token=? AND scope=?',(source,self.scope)).fetchone()
        if not row:raise ProtocolError('游标确认不属于当前绑定')
        if reason:
            db.execute('UPDATE tx_source SET reason=? WHERE scope=? AND kind=? AND id=?',
                       (reason,self.scope,row['kind'],row['id']))
        db.execute('UPDATE tx_message SET acked=1 WHERE scope=? AND kind=? AND id=?',(self.scope,row['kind'],row['id']))
        db.execute('UPDATE tx_source SET acked=1 WHERE scope=? AND kind=? AND id=?',(self.scope,row['kind'],row['id']))
        streams=db.execute('SELECT DISTINCT stream,epoch FROM tx_source WHERE scope=?',(self.scope,)).fetchall()
        for item in streams:self._advance(db,item['stream'],item['epoch'])

    def receipt(self, command):
        with self.db() as db:
            rows=db.execute("SELECT data FROM tx_message WHERE scope=? AND kind='receipt'",(self.scope,)).fetchall()
        found=[]
        for row in rows:
            env=json.loads(row['data'])
            if env['command_id']!=command['command_id']:continue
            body=env['payload']
            if env.get('control_version')!=command['control_version']:raise ProtocolError('回执控制版本不符')
            for key in ('command_id','account_uid','peer_id','content_hash'):
                if env.get(key)!=command[key] or body.get(key)!=command[key]:
                    raise ProtocolError('回执与原命令身份或摘要不符')
            value=result(command,body.get('status'),body.get('evidence'))
            if body.get('native_id'):value['native_id']=body['native_id']
            found.append(value)
        terminal={r['status'] for r in found if r['status'] in ('sent','failed','cancelled')}
        if len(terminal)>1:return result(command,'unknown','conflicting-native-receipts')
        if terminal:return next(r for r in reversed(found) if r['status'] in terminal)
        return found[-1] if found else None

    @replica_locked
    def event(self, event, control=None):
        event={k:v for k,v in event.items() if k not in ('transport','source_token','mail_uid','uidvalidity','object_key','received_at','transport_replay')}
        source_seq=event.pop('source_seq',None)
        identity=token(event.get('event_id'));token(event.get('peer_id'));fp=digest(event)
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            old=db.execute('SELECT * FROM tx_event WHERE scope=? AND id=?',(self.scope,identity)).fetchone()
            if not old:self._replicas.record_media(db,'event:'+identity,event)
            expired=self._replicas.blocked(db, 'event:'+identity, self.clock())
            if old:
                if old['original_hash']!=fp:raise ProtocolError('原生事件ID正文冲突')
                if control is not None:
                    saved=db.execute('SELECT data FROM tx_event_control WHERE scope=? AND id=?',(self.scope,identity)).fetchone()
                    if (json.loads(saved['data']) if saved else {})!=control:raise ProtocolError('原生事件控制屏障冲突')
                value=json.loads(old['data'])
                if source_seq is not None and source_seq!=value['source_seq']:raise ProtocolError('事件源序号冲突')
                return self._replicas.stub(value) if expired else value
            if expired:raise ReplicaExpired('REPLICA_BODY_EXPIRED')
            seq=db.execute('SELECT COALESCE(MAX(seq),0)+1 FROM tx_event WHERE scope=?',(self.scope,)).fetchone()[0]
            if source_seq is not None and source_seq!=seq:raise ProtocolError('事件源序号不连续')
            value={**event,'source_seq':seq}
            db.execute('INSERT INTO tx_event(scope,id,seq,original_hash,data) VALUES(?,?,?,?,?)',(self.scope,identity,seq,fp,canonical(value).decode()))
            db.execute('INSERT INTO tx_event_control VALUES(?,?,?)',(self.scope,identity,canonical(control or {}).decode()))
            return value

    def event_control(self,identity):
        with self.db() as db:
            row=db.execute('SELECT data FROM tx_event_control WHERE scope=? AND id=?',(self.scope,identity)).fetchone()
        return json.loads(row['data']) if row else {}

    def source_highwater(self):
        with self.db() as db:
            return db.execute('SELECT COALESCE(MAX(seq),0) FROM tx_event WHERE scope=?',
                              (self.scope,)).fetchone()[0]


class _Transport:
    route=''
    def __init__(self,binding,path,*,clock=time.time,ack_timeout=90,envelope_ttl=604800):
        if ack_timeout<=0 or envelope_ttl<=0:raise TransportUnavailable('TRANSPORT_TIMEOUT_CONFIGURATION_INVALID')
        self.binding,self.clock,self.ack_timeout,self.envelope_ttl=binding,clock,ack_timeout,envelope_ttl
        self.codec=Codec(binding,clock=clock);self.store=_Store(path,binding,clock=clock)
        self._replicas=self.store._replicas

    def _command(self,command,kind):
        validate_command(command,self.binding)
        if command['transport']!=self.route:raise ProtocolError('命令与适配器主通道不符')
        now=self.clock()
        identity=command['command_id'] if kind=='command' else kind+'-'+command['command_id']
        return envelope(self.binding,kind,command,message_id=identity,
                        command_id=command['command_id'],peer_id=command['peer_id'],content_hash=command['content_hash'],
                        control_version=command['control_version'],created_at=now,
                        expires_at=command['expires_at'] if kind=='command' else now+self.envelope_ttl)

    def _submit(self,command,kind):
        data=self._command(command,kind)
        operation=kind if kind in ('command','query') else kind+':'+str(int(self.clock()//self.envelope_ttl))
        old=self.store.claim(command,operation,self.route,self.clock())
        if old:
            receipt=self.store.receipt(command)
            if receipt:return receipt
            return self._waiting(command) if kind=='command' and old['status']=='pending' else old
        if kind=='command' and command['expires_at']<=self.clock():
            return self.store.outcome(command,operation,'failed','expired-before-submission')
        try:
            blob=self.store.packet(data['message_id'],data,self.codec)
        except ProtocolError:
            return self.store.outcome(command,operation,'failed','protocol-preflight-rejected-before-network')
        try:
            self._publish(data,blob)
        except Exception:
            return self.store.outcome(command,operation,'unknown','transport-submission-outcome-unknown')
        self.store.outcome(command,operation,'pending','transport-accepted-awaiting-native-evidence')
        return result(command,'accepted','transport-accepted-awaiting-native-evidence')

    def send(self,command):return self._submit(command,'command')
    def cancel(self,command):
        self._submit(command,'cancel')
        return self.reconcile(command)
    def ack(self,source_token):self.store.ack(source_token)
    def _waiting(self,command):
        with self.store.db() as db:
            row=db.execute("SELECT * FROM tx_outbox WHERE scope=? AND id=? AND op='command'",(self.store.scope,command['command_id'])).fetchone()
        if not row:return result(command,'unknown','submission-record-unavailable')
        if row and (row['status']=='unknown' or self.clock()-row['created']>=self.ack_timeout):return result(command,'unknown','awaiting-native-reconciliation')
        return result(command,'pending','awaiting-native-receipt')
    def _incoming(self,blob):return self.codec.unpack(blob)
    def _pending(self,stream,limit):
        rows=self.store.pending(stream)[:limit]
        for row in rows:self.codec._validate(row['envelope'])
        return rows
    def publish_catalog(self,payload):return self._publish_document('catalog',payload)
    def publish_contacts(self,payload):return self._publish_document('contacts',payload)

    def _queue_reset_control(self, kind, payload):
        validate_session_reset(payload, self.binding, ack=kind == 'session_reset_ack')
        if payload['transport'] != self.route:
            raise ProtocolError('SESSION_RESET_TRANSPORT_MISMATCH')
        # Only these idempotent controls receive distinct retry envelopes.
        # Ordinary uncertain text uploads retain their existing protection.
        bucket = int(self.clock() // 30)
        snapshot = payload.get('snapshot_hash') if payload['phase'] in ('applied', 'barrier_ready', 'complete') else ''
        identity = kind + '-' + digest([payload['reset_id'], payload['request_hash'], payload['phase'],
                                       snapshot, payload.get('code', ''), bucket])[:48]
        with self._replicas.lock():
            with self.store.db() as db:
                old = db.execute('SELECT data FROM tx_publication WHERE scope=? AND id=? AND route=?',
                                 (self.store.scope, identity, self.route)).fetchone()
            if old:
                return identity
            data = envelope(self.binding, kind, payload, message_id=identity,
                            created_at=self.clock(), expires_at=self.clock() + self.envelope_ttl)
            self._queue_publication(data)
        return identity

    def queue_session_reset(self, payload):
        return self._queue_reset_control('session_reset', payload)

    def queue_session_reset_ack(self, payload):
        return self._queue_reset_control('session_reset_ack', payload)
    def _publish_document(self,kind,payload):
        data=envelope(self.binding,kind,payload,message_id=kind+'-'+digest(payload)[:32],created_at=self.clock(),expires_at=self.clock()+self.envelope_ttl)
        self._publish_durable(data)
        return data['message_id']

    def queue_receipt(self,command,outcome):
        validate_command(command,self.binding)
        for key in ('command_id','account_uid','peer_id','content_hash'):
            if outcome.get(key)!=command[key]:raise ProtocolError('不能发布不匹配的回执')
        result(command,outcome.get('status'),outcome.get('evidence'))
        outcome={key:value for key,value in outcome.items() if key in ('command_id','account_uid','peer_id','content_hash','status','evidence','native_id','executed_at','reason','code')}
        data=envelope(self.binding,'receipt',outcome,message_id='receipt-'+command['command_id']+'-'+digest(outcome)[:16],
                      command_id=command['command_id'],peer_id=command['peer_id'],content_hash=command['content_hash'],
                      control_version=command['control_version'],created_at=self.clock(),expires_at=self.clock()+self.envelope_ttl)
        self._queue_publication(data)
        return data['message_id']

    def publish_receipt(self,command,outcome):
        identity=self.queue_receipt(command,outcome)
        self.flush_publications()
        return identity

    @replica_locked
    def _queue_publication(self,data):
        self.store.packet(data['message_id'],data,self.codec)
        with self.store.db() as db:
            if self.store.body_expired(data, db):raise ReplicaExpired('REPLICA_BODY_EXPIRED')
            db.execute('INSERT INTO tx_publication(scope,id,route,data) VALUES(?,?,?,?) ON CONFLICT(scope,id,route) DO UPDATE SET uploaded=0,data=excluded.data',(self.store.scope,data['message_id'],self.route,canonical(data).decode()))
            row=db.execute('SELECT rowid,data FROM tx_publication WHERE scope=? AND id=? AND route=?',
                           (self.store.scope,data['message_id'],self.route)).fetchone()
            self._replicas.record(db,'tx_publication',row[0],row[1],self._replicas.source(data))

    def _publish_durable(self,data):
        if data['kind'] not in ('catalog','contacts'):
            self._queue_publication(data)
            self.flush_publications()
            return
        # Full directory snapshots have independent identities. An older unknown
        # snapshot must remain auditable without suppressing a new observation.
        with self._replicas.lock():
            if self.store.body_expired(data):raise ReplicaExpired('REPLICA_BODY_EXPIRED')
            with self.store.db() as db:
                old=db.execute('SELECT data,uploaded FROM tx_publication WHERE scope=? AND id=? AND route=?',
                               (self.store.scope,data['message_id'],self.route)).fetchone()
            if old:
                saved=json.loads(old['data'])
                data={**data,'created_at':saved['created_at'],'expires_at':saved['expires_at']}
            # Reusing a snapshot may neither renew its report time nor re-sign an
            # expired packet. A later observation needs its own snapshot payload.
            self.codec._validate(data)
            if not old:self._queue_publication(data)
            blob=self.store.packet(data['message_id'],data,self.codec)
            if old and old['uploaded']:return
            self._publish(data,blob)
            with self.store.db() as db:
                db.execute('UPDATE tx_publication SET uploaded=1 WHERE scope=? AND id=? AND route=?',
                           (self.store.scope,data['message_id'],self.route))

    def flush_publications(self,limit=50):
        if not 1<=limit<=200:raise ValueError('发布批量须为1至200')
        with self._replicas.lock():
            # Handshake retries supersede only older envelopes for the same
            # logical reset. An uncertain text/receipt is never reissued here.
            with self.store.db() as db:
                controls=db.execute('''SELECT p.id,p.data FROM tx_publication p
                    WHERE p.scope=? AND p.route=? AND p.uploaded=0
                    AND json_extract(p.data,'$.kind') IN ('session_reset','session_reset_ack')
                    AND p.rowid=(SELECT MAX(q.rowid) FROM tx_publication q WHERE q.scope=p.scope AND q.route=p.route
                        AND json_extract(q.data,'$.kind')=json_extract(p.data,'$.kind')
                        AND json_extract(q.data,'$.payload.reset_id')=json_extract(p.data,'$.payload.reset_id'))
                    ORDER BY p.rowid LIMIT ?''',(self.store.scope,self.route,limit)).fetchall()
            control_error=None
            for row in controls:
                try:
                    data=json.loads(row['data'])
                    self._publish(data,self.store.packet(row['id'],data,self.codec))
                    with self.store.db() as db:db.execute('UPDATE tx_publication SET uploaded=1 WHERE scope=? AND id=? AND route=?',(self.store.scope,row['id'],self.route))
                except Exception as exc:
                    control_error=exc
            with self.store.db() as db:
                live,args=self._replicas.live_sql(db, self._replicas.source_sql('data'), self.clock())
                rows=db.execute(f"SELECT id,data FROM tx_publication WHERE scope=? AND route=? AND uploaded=0 AND {live} AND json_extract(data,'$.kind') NOT IN ('session_reset','session_reset_ack') ORDER BY rowid LIMIT ?",(self.store.scope,self.route,*args,limit-len(controls))).fetchall()
            published=0
            for row in rows:
                data=json.loads(row['data'])
                if self.store.body_expired(data):continue
                if data['expires_at']<=self.clock():
                    data['created_at']=self.clock();data['expires_at']=self.clock()+self.envelope_ttl
                self._publish(data,self.store.packet(row['id'],data,self.codec))
                with self.store.db() as db:db.execute('UPDATE tx_publication SET uploaded=1 WHERE scope=? AND id=? AND route=?',(self.store.scope,row['id'],self.route))
                published+=1
            if control_error is not None:raise control_error
            return published+len(controls)

    def _event_envelope(self,value,control=None):
        data=envelope(self.binding,'event',value,message_id=value['event_id'],peer_id=token(value['peer_id']),created_at=self.clock(),expires_at=self.clock()+self.envelope_ttl)
        control=self.store.event_control(value['event_id']) if control is None else control
        if not isinstance(control,dict) or set(control)-{'manual_fence_id','manual_fence_version'}:raise ProtocolError('事件控制元数据无效')
        return {**data,**control}

    def queue_event(self,event,*,routes=None,control=None):
        # The caller may enqueue every authorized route before touching network.
        routes=tuple(routes) if routes is not None else (self.route,)
        if not routes or not set(routes)<=set(TRANSPORTS):raise ProtocolError('上行路由集合无效')
        self.codec._validate(self._event_envelope(event,control))
        with self._replicas.lock():
            with self.store.db() as db:
                expired=self._replicas.source_blocked(db, 'event:'+event['event_id'], self.clock())
                if expired:
                    old=db.execute('SELECT seq FROM tx_event WHERE scope=? AND id=?',(self.store.scope,event['event_id'])).fetchone()
                    if not old:return None
            value=self.store.event(event,control)
            if expired:return None
            data=self._event_envelope(value)
            self.store.packet('event-'+value['event_id'],data,self.codec)
            with self.store.db() as db:
                db.execute('BEGIN IMMEDIATE')
                for route in routes:db.execute('INSERT INTO tx_event_route(scope,id,route) VALUES(?,?,?) ON CONFLICT(scope,id,route) DO UPDATE SET uploaded=0',(self.store.scope,value['event_id'],route))
            return value['source_seq']

    def publish_event(self,event):
        seq=self.queue_event(event)
        self.flush_events(limit=200)
        return seq

    def queue_replay(self,first_seq,last_seq,*,routes=None):
        if type(first_seq) is not int or type(last_seq) is not int or first_seq<1 or last_seq<first_seq or last_seq-first_seq+1>200:
            raise ValueError('管理员重放范围须为连续1至200条源记录')
        routes=tuple(routes) if routes is not None else (self.route,)
        if not routes or not set(routes)<=set(TRANSPORTS):raise ProtocolError('上行路由集合无效')
        with self._replicas.lock(), self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            rows=db.execute('SELECT id,seq,data FROM tx_event WHERE scope=? AND seq>=? AND seq<=? ORDER BY seq',(self.store.scope,first_seq,last_seq)).fetchall()
            if [row['seq'] for row in rows]!=list(range(first_seq,last_seq+1)):raise ProtocolError('源账本缺口不能凭空补造')
            rows=[row for row in rows if not self._replicas.blocked(db,'event:'+row['id'],self.clock())
                  and not self._replicas.media_missing(db,'event:'+row['id'],json.loads(row['data']))]
            for row in rows:
                db.execute('UPDATE tx_event SET replay=1 WHERE scope=? AND id=?',(self.store.scope,row['id']))
                for route in routes:db.execute('INSERT INTO tx_event_route(scope,id,route) VALUES(?,?,?) ON CONFLICT(scope,id,route) DO UPDATE SET uploaded=0',(self.store.scope,row['id'],route))
        return [row['seq'] for row in rows]

    def flush_events(self,limit=50):
        if not 1<=limit<=200:raise ValueError('发布批量须为1至200')
        with self._replicas.lock():return self._flush_events_locked(limit)

    def _flush_events_locked(self,limit):
        with self.store.db() as db:
            live,args=self._replicas.live_sql(db, "'event:'||e.id", self.clock(),body_expression='e.data')
            rows=db.execute(f'SELECT e.id,e.data,e.replay FROM tx_event e JOIN tx_event_route r ON e.scope=r.scope AND e.id=r.id WHERE e.scope=? AND r.route=? AND r.uploaded=0 AND {live} ORDER BY e.seq LIMIT ?',(self.store.scope,self.route,*args,limit)).fetchall()
        published=0
        for row in rows:
            with self.store.db() as db:
                if self._replicas.blocked(db, 'event:'+row['id'], self.clock()):continue
                if self._replicas.media_missing(db,'event:'+row['id'],json.loads(row['data'])):continue
            value=json.loads(row['data']);data=self._event_envelope(value)
            if row['replay']:data['transport_replay']=True
            blob=self.store.packet('event-'+value['event_id'],data,self.codec)
            self._publish_event(data,blob)
            with self.store.db() as db:db.execute('UPDATE tx_event_route SET uploaded=1 WHERE scope=? AND id=? AND route=?',(self.store.scope,value['event_id'],self.route))
            published+=1
        self._after_events()
        return published

    def _after_events(self):pass

    def quarantined(self,limit=50):
        with self.store.db() as db:
            rows=db.execute("SELECT token,stream,epoch,position,reason FROM tx_source WHERE scope=? AND kind='quarantine' ORDER BY rowid DESC LIMIT ?",(self.store.scope,min(max(int(limit),1),200))).fetchall()
        return [dict(row) for row in rows]


class TransportRouter:
    """Use exact frozen command route. Missing routes never trigger fallback."""
    def __init__(self,adapters):self.adapters=adapters
    def _adapter(self,command):
        route=command.get('transport')
        # A command frozen on the retired mail route stays readable but can never be routed.
        if route not in TRANSPORTS:raise TransportUnavailable('TRANSPORT_ROUTE_RETIRED')
        adapter=self.adapters.get((command.get('owner_user_id'),command.get('account_uid'),route)) or self.adapters.get(route)
        if adapter is None:raise TransportUnavailable('NOT_CONFIGURED: TRANSPORT')
        binding=adapter.binding
        if any(command.get(k)!=getattr(binding,k) for k in ('owner_user_id','account_uid','workbench_id')):raise ProtocolError('传输绑定身份不符')
        return adapter
    def send(self,command):return self._adapter(command).send(command)
    def reconcile(self,command):return self._adapter(command).reconcile(command)
    def cancel(self,command):return self._adapter(command).cancel(command)

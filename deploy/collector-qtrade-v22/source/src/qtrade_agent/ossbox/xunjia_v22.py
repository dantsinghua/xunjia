"""Current V2.2 collector core. It never starts an IM account or a native sender.

The existing Agent owns this worker and its event hook. The institution collector
supplies the transport; this core owns guarded receiver execution and durable state.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
import time

log = logging.getLogger('qtrade.ossbox.xunjia_v22')

# A media fact is retried this many times before the event is marked failed.
MEDIA_ATTEMPTS = 3
INTAKE_RETRY_MAX_SECONDS = 60
STOP_TIMEOUT_SECONDS = 120
_HASH_BLOCK = 1024 * 1024
_SPOOL_CACHE_LIMIT = 4096


def error_code(exc):
    """Fixed code for status and logs, never message text or paths."""
    value = exc.args[0] if getattr(exc, 'args', None) else None
    if isinstance(value, str) and re.fullmatch(r'[A-Z][A-Z0-9_:]{2,79}', value):
        return value
    return type(exc).__name__


def _file_sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as source:
        for block in iter(lambda: source.read(_HASH_BLOCK), b''):
            digest.update(block)
    return digest.hexdigest()


class XunjiaV22Host:
    def __init__(self, *, store, bus, loop, binding, bridge, port, state_path,
                 legacy_inbox_disabled, media_provider=None):
        if not callable(legacy_inbox_disabled):
            raise ValueError('invalid_collector_execution_policy')
        if not legacy_inbox_disabled():
            raise RuntimeError('legacy_xunjia_inbox_must_be_disabled')
        if getattr(bus, 'supports_xunjia_v22_guard', False) is not True:
            raise RuntimeError('qtrade_v22_native_guard_not_installed')
        if bridge.binding != binding or port.binding != binding:
            raise ValueError('collector_binding_mismatch')
        self.store, self.bus, self.loop = store, bus, loop
        self.binding, self.bridge, self.port = binding, bridge, port
        self.ledger = bridge.ledger
        self.legacy_inbox_disabled = legacy_inbox_disabled
        self.media_provider = media_provider
        self.state_path = Path(state_path)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._active = False
        self._intake_ok = True
        self._replay_ready = False
        # Unverifiable native identity stays closed; I/O failures recover after replay.
        self._intake_block = None
        self._intake_recovery = None
        self.last_run = None
        self.media_failures = 0
        self.last_media_error = None
        self._spool_verified = {}
        self._worker = None
        self._wake = asyncio.Event()
        self._tick_lock = asyncio.Lock()
        self.port.execution_permission = self.permission
        quiescent = getattr(self.port, 'quiescent', None)
        self.bridge.native_quiescent = quiescent if callable(quiescent) else None
        self.bridge.native_send = self._send
        self.bridge.native_reconcile = self._reconcile
        self.bridge.readiness_guard = self._publication_ready
        for adapter in self.bridge.adapters.values():
            adapter.readiness_guard = self._publication_ready
            adapter.publication_guard = self._source_ready
        identity = json.dumps([binding.owner_user_id, binding.account_uid, binding.workbench_id] + ([self.port.channel] if self.port.channel != 'qidian' else []))
        with self._db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS host_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS host_event (event_id TEXT PRIMARY KEY, body TEXT NOT NULL,
                    published INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS host_media (event_id TEXT PRIMARY KEY, body TEXT NOT NULL,
                    fingerprint TEXT NOT NULL DEFAULT '', checked_at REAL NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS host_media_chunk (sha256 TEXT NOT NULL, route TEXT NOT NULL,
                    position INTEGER NOT NULL, PRIMARY KEY(sha256,route,position));
                CREATE TABLE IF NOT EXISTS host_native (native_key TEXT PRIMARY KEY, original_id TEXT NOT NULL,
                    text_hash TEXT NOT NULL, revoked INTEGER NOT NULL, outbox_seq INTEGER NOT NULL DEFAULT 0);
            ''')
            if 'attempts' not in {r['name'] for r in db.execute('PRAGMA table_info(host_media)')}:
                db.execute('ALTER TABLE host_media ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0')
            old = db.execute("SELECT value FROM host_meta WHERE key='binding'").fetchone()
            if old is not None and old['value'] != identity:
                raise ValueError('collector_state_belongs_to_another_binding')
            db.execute("INSERT OR IGNORE INTO host_meta VALUES('binding',?)", (identity,))
            if db.execute("SELECT 1 FROM host_meta WHERE key='installation_seq'").fetchone() is None:
                bounds = self.store.outbox_seq_bounds() if hasattr(self.store, 'outbox_seq_bounds') else (None, None)
                db.execute("INSERT INTO host_meta VALUES('installation_seq',?)", (str(bounds[1] or 0),))
            db.execute("INSERT OR IGNORE INTO host_meta VALUES('replayed_seq','0')")

    def _db(self):
        from relay.gateway_paths import state_db
        return state_db(self.state_path, timeout=5, full_sync=False)

    def _source_ready(self):
        return (self._intake_ok and self.legacy_inbox_disabled()
                and self.port._account() is not None)

    def _publication_ready(self):
        if not self._active or not self._replay_ready or not self._source_ready():
            return False
        with self._db() as db:
            return db.execute('SELECT 1 FROM host_event WHERE published=0 LIMIT 1').fetchone() is None

    def permission(self, command):
        return bool(self._publication_ready() and self.ledger.permission(command) is True
                    and all(getattr(adapter, 'receive_ready', lambda: True)() for adapter in self.bridge.adapters.values()))

    def _send(self, command):
        from server.file_gateway_transport import require_collector_ready
        if command.get('business_version') != '2.2':
            return {'status': 'failed', 'evidence': 'collector-requires-business-version-2.2'}
        if not self._active or not self._intake_ok or not self.legacy_inbox_disabled():
            return {'status': 'failed', 'evidence': 'qtrade-v2-native-disabled'}
        require_collector_ready(self._publication_ready)
        return self.port.native_send(command)

    def _reconcile(self, command):
        from server.file_gateway_transport import require_collector_ready
        require_collector_ready(self._publication_ready)
        return self.port.native_reconcile(command)

    def get_session_reset_status(self, account_id):
        """Read the shared ledger only for this port's unique bound account."""
        account = self.port._account()
        if (not account or account.get('id') != account_id
                or account.get('channel') != self.port.channel
                or str(account.get('self_uid')) != self.binding.account_uid):
            return None
        current = self.ledger.reset_status()
        epoch = self.ledger.account_epoch()
        if type(epoch) is not int or epoch < 0:
            raise ValueError('session_reset_status_unavailable')
        reset = None
        if current is None:
            if epoch != 0:
                raise ValueError('session_reset_status_unavailable')
        else:
            phases = {'waiting_native', 'barrier_ready', 'complete', 'blocked'}
            if (not isinstance(current, dict) or current.get('phase') not in phases
                    or type(current.get('account_epoch')) is not int
                    or current['account_epoch'] != epoch):
                raise ValueError('session_reset_status_unavailable')
            if current['phase'] == 'complete':
                fingerprint = current.get('snapshot_hash')
                if (not isinstance(current.get('reset_id'), str) or not current['reset_id']
                        or not isinstance(fingerprint, str) or len(fingerprint) != 64
                        or set(fingerprint) - set('0123456789abcdef')
                        or not isinstance(current.get('snapshot'), dict)
                        or current['snapshot'].get('account_epoch') != epoch):
                    raise ValueError('session_reset_status_unavailable')
            reset = {key: current.get(key) for key in
                     ('reset_id', 'phase', 'account_epoch', 'snapshot_hash', 'snapshot', 'code')}
        return {'available': True, 'account_id': account_id,
                'workbench_id': self.binding.workbench_id, 'account_uid': self.binding.account_uid,
                'account_epoch': epoch, 'reset': reset}

    def observe(self, *, event, payload, account_id=None, event_id='', channel=None,
                trace_id=None, now_ms=None, historical=False, source_seq=0):
        if event != 'message' or channel != self.port.channel:
            return
        try:
            # Event payload is already the committed QTrade message snapshot.
            row = dict(payload)
            row['account_id'] = account_id or row.get('account_id')
            row['session_id'] = (row.get('session') or {}).get('id', row.get('session_id'))
            if 'ts_ms' not in row:
                row['ts_ms'] = datetime.fromisoformat(row['ts'].replace('Z', '+00:00')).timestamp() * 1000
            bound = self.port._account()
            if not bound or row['account_id'] != bound['id']:
                return
            if not source_seq and event_id and hasattr(self.store, 'con'):
                position = self.store.con.execute("SELECT seq FROM events_outbox WHERE target='ws' AND event_id=?", (event_id,)).fetchone()
                source_seq = position['seq'] if position else 0
            identity = getattr(self.store, 'native_identity', lambda _: {})(bound['id'])
            if identity and (not source_seq or source_seq <= identity.get('outbox_seq', 0)):
                return
            row['source_seq'] = source_seq
            row['native_account_uid'] = payload.get('native_account_uid', str(bound['self_uid']))
            row['identity_epoch'] = payload.get('identity_epoch', identity.get('epoch', 0))
            lookup = getattr(self.store, 'get_message', None)
            if callable(lookup):
                message = lookup(row.get('id')) if row.get('id') else None
                if (message is None or message.get('identity_epoch', 0) != identity.get('epoch', 0)
                        or message.get('ext_msg_id') != row.get('ext_msg_id')
                        or message.get('dir') != row.get('dir') or message.get('session_id') != row.get('session_id')):
                    return
            data = self.port.normalize_native_message(row, live=not historical)
            native_key = json.dumps([data['peer_id'], data['direction'], data['ext_msg_id']])
            text_hash = hashlib.sha256(data['text'].encode()).hexdigest()
            revoked = int(bool(row.get('revoked')))
            if not source_seq and event_id and hasattr(self.store, 'con'):
                position = self.store.con.execute("SELECT seq FROM events_outbox WHERE target='ws' AND event_id=?", (event_id,)).fetchone()
                source_seq = position['seq'] if position else 0
            with self._lock, self._db() as db:
                previous = db.execute('SELECT * FROM host_native WHERE native_key=?', (native_key,)).fetchone()
                if previous and source_seq and source_seq <= previous['outbox_seq']:
                    return
                if previous and previous['text_hash'] == text_hash and previous['revoked'] == revoked:
                    db.execute('UPDATE host_native SET outbox_seq=MAX(outbox_seq,?) WHERE native_key=?', (source_seq, native_key))
                    return
                original = previous['original_id'] if previous else data['event_id']
                if revoked or previous:
                    kind = 'retract' if revoked else 'edit'
                    data.update(kind=kind, target_event_id=original)
                    data['event_id'] = 'qtrade-' + hashlib.sha256(json.dumps(
                        [original, kind, event_id or text_hash], separators=(',', ':')).encode()).hexdigest()
                # This barrier is synchronous and local: never queue network work first.
                if data['direction'] == 'in' and not data['historical']:
                    self.ledger.begin_inbound(data['event_id'], data['peer_id'])
                elif data['direction'] == 'out':
                    self.ledger.stage_out(data, self.bridge.echo_wait_seconds)
                db.execute('INSERT OR IGNORE INTO host_event(event_id,body) VALUES(?,?)',
                    (data['event_id'], json.dumps(data, ensure_ascii=False)))
                db.execute('INSERT INTO host_native VALUES(?,?,?,?,?) ON CONFLICT(native_key) DO UPDATE SET text_hash=excluded.text_hash,revoked=excluded.revoked,outbox_seq=excluded.outbox_seq',
                    (native_key, original, text_hash, revoked, source_seq))
            if self.loop.is_running():
                self.loop.call_soon_threadsafe(self._wake.set)
        except Exception as exc:
            self._intake_failed(exc, source_seq)
            raise

    def _block_intake(self, code):
        self._intake_ok = False
        self._intake_block = code
        self._intake_recovery = None

    def _intake_failed(self, exc, source_seq):
        self._intake_ok = False
        if self._intake_block is not None or not isinstance(exc, (sqlite3.OperationalError, OSError)):
            self._block_intake(self._intake_block or 'NATIVE_INTAKE_FAILED')
            log.error('V2.2 native intake failed (%s); automatic native sending blocked', error_code(exc))
            return
        previous = self._intake_recovery or {}
        delay = min(INTAKE_RETRY_MAX_SECONDS, previous.get('delay', 0.5) * 2)
        until = max(source_seq or 0, previous.get('until_seq') or 0) or None
        self._intake_recovery = {'until_seq': until, 'delay': delay, 'retry_at': time.monotonic() + delay,
                                 'code': error_code(exc)}
        log.warning('V2.2 native intake I/O failed (%s); sending paused until replay recovers', error_code(exc))

    def _outbox_high(self):
        bounds = self.store.outbox_seq_bounds() if hasattr(self.store, 'outbox_seq_bounds') else (None, None)
        return bounds[1] or 0

    def _try_recover_intake(self):
        """Reopen sending only once replay has re-observed every event up to the failure."""
        recovery = self._intake_recovery
        if recovery is None or self._intake_block is not None or time.monotonic() < recovery['retry_at']:
            return
        if recovery['until_seq'] is None:
            recovery['until_seq'] = self._outbox_high()
        with self._db() as db:
            db.execute("UPDATE host_meta SET value=value WHERE key='binding'")
            cursor = int(db.execute("SELECT value FROM host_meta WHERE key='replayed_seq'").fetchone()['value'])
        if cursor < recovery['until_seq']:
            return
        self._intake_recovery = None
        self._intake_ok = True
        log.warning('V2.2 native intake recovered after %s', recovery['code'])

    def _replay(self):
        if not hasattr(self.store, 'con'):
            return True
        with self._db() as db:
            cursor = int(db.execute("SELECT value FROM host_meta WHERE key='replayed_seq'").fetchone()['value'])
            installed = int(db.execute("SELECT value FROM host_meta WHERE key='installation_seq'").fetchone()['value'])
        rows = self.store.con.execute("SELECT seq,event_id,event,account_id,channel,payload_json,ts_ms FROM events_outbox WHERE target='ws' AND seq>? ORDER BY seq LIMIT 200", (cursor,)).fetchall()
        for row in rows:
            self.observe(event=row['event'], payload=json.loads(row['payload_json']), account_id=row['account_id'],
                channel=row['channel'], event_id=row['event_id'], now_ms=row['ts_ms'], historical=row['seq'] <= installed, source_seq=row['seq'])
            with self._db() as db:
                db.execute("UPDATE host_meta SET value=? WHERE key='replayed_seq'", (str(row['seq']),))

        return len(rows) < 200

    def _flush_native(self):
        self._replay_ready = False
        self._replay_ready = self._replay()
        self._try_recover_intake()
        with self._db() as db:
            rows = db.execute('SELECT event_id,body FROM host_event WHERE published=0 ORDER BY rowid LIMIT 200').fetchall()
        for row in rows:
            data = json.loads(row['body'])
            account = self.port._account()
            identity = getattr(self.store, 'native_identity', lambda _: {})(account['id']) if account else {}
            if (data.get('native_account_uid') != self.binding.account_uid
                    or data.get('identity_epoch') != identity.get('epoch', 0)
                    or data.get('channel') != self.port.channel):
                # Preserve unverifiable pre-upgrade work without replaying it as a new login.
                self._block_intake('NATIVE_IDENTITY_UNVERIFIED')
                log.error('Native pending identity is unverified; automatic sending blocked')
                continue
            if data.get('media') and callable(self.media_provider):
                data = self._attach_media(data)
            self.bridge.publish_native(data, historical=data.get('historical', False))
            with self._db() as db:
                db.execute('UPDATE host_event SET published=1 WHERE event_id=?', (row['event_id'],))
        try:
            self._flush_media()
        except Exception as exc:
            self._media_failed(exc)

    def _attach_media(self, data):
        """A failing media fact never blocks the event text or later events."""
        from relay.protocol import digest
        data['media_manifest_id'] = 'native-media-' + digest([self.binding.account_uid, self.port.channel, data['event_id']])
        attempts = 0
        try:
            data.update(self._prepare_media(data))
        except Exception as exc:
            self._media_failed(exc)
            data.update(attachments=[], media_state='pending')
            attempts = 1
        with self._db() as db:
            db.execute('INSERT OR IGNORE INTO host_media(event_id,body,attempts) VALUES(?,?,?)',
                       (data['event_id'], json.dumps(data, ensure_ascii=False), attempts))
            db.execute('UPDATE host_event SET body=? WHERE event_id=?',
                       (json.dumps(data, ensure_ascii=False), data['event_id']))
        if not attempts:
            try:
                self._publish_media_chunks(data)
            except Exception as exc:
                # The host_media row stays queued; _flush_media retries the chunks.
                self._media_failed(exc)
        return data

    def _media_failed(self, exc):
        self.media_failures += 1
        self.last_media_error = error_code(exc)
        log.warning('V2.2 native media unavailable for one event (%s); later events continue', self.last_media_error)

    def _spool_valid(self, path, sha):
        """Stream-hash a spool file once; unchanged (size, mtime) skips re-reading it."""
        try:
            stat = path.stat()
        except OSError:
            return False
        key = (stat.st_size, stat.st_mtime_ns, sha)
        if self._spool_verified.get(str(path)) == key:
            return True
        try:
            valid = path.is_file() and _file_sha256(path) == sha
        except OSError:
            return False
        if valid:
            self._remember_spool(path, sha)
        return valid

    def _remember_spool(self, path, sha):
        stat = path.stat()
        if len(self._spool_verified) >= _SPOOL_CACHE_LIMIT:
            self._spool_verified.clear()
        self._spool_verified[str(path)] = (stat.st_size, stat.st_mtime_ns, sha)

    def _spool(self, root, sha, source):
        if isinstance(source, bytes):
            if hashlib.sha256(source).hexdigest() != sha:
                raise ValueError('NATIVE_MEDIA_HASH_MISMATCH')
        elif not isinstance(source, (str, os.PathLike)):
            raise ValueError('NATIVE_MEDIA_HASH_MISMATCH')
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = root / sha
        if path.exists():
            if not self._spool_valid(path, sha):
                raise ValueError('NATIVE_MEDIA_SPOOL_CORRUPT')
            return
        temporary = root / (sha + '.pending')
        digest = hashlib.sha256()
        with temporary.open('wb') as out:
            if isinstance(source, bytes):
                out.write(source)
            else:
                with open(source, 'rb') as stream:
                    for block in iter(lambda: stream.read(_HASH_BLOCK), b''):
                        out.write(block)
                        digest.update(block)
            out.flush()
            os.fsync(out.fileno())
        if not isinstance(source, bytes) and digest.hexdigest() != sha:
            temporary.unlink(missing_ok=True)
            raise ValueError('NATIVE_MEDIA_HASH_MISMATCH')
        temporary.replace(path)
        path.chmod(0o600)
        # Windows cannot open a directory for fsync; NTFS journals the rename itself.
        if os.name != 'nt':
            directory_fd = os.open(root, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        self._remember_spool(path, sha)

    def _prepare_media(self, event):
        facts = self.media_provider(event)
        sources = {**facts.pop('_media_blobs', {}), **facts.pop('_media_files', {})}
        root = self.state_path.parent / 'native-media'
        for sha, source in sources.items():
            self._spool(root, sha, source)
        # A restart or MediaStore expiration cannot erase already spooled bytes.
        previous = event.get('attachments', [])
        if facts.get('media_state') == 'pending' and previous and len(previous) == len(event.get('media', [])):
            valid = True
            for item in previous:
                if item.get('content_base64'):
                    continue
                sha = item.get('sha256', '')
                path = root / sha if len(sha) == 64 and not set(sha) - set('0123456789abcdef') else None
                if path is None or not self._spool_valid(path, sha):
                    valid = False; break
            if valid:
                facts = {'attachments': previous, 'media': event['media'],
                         'media_state': 'chunked' if any('content_base64' not in a for a in previous) else 'ready'}
        return facts

    def _publish_media_chunks(self, event):
        import base64
        from relay.gateway_paths import CONTRACT, CHUNK_BYTES, MAX_FILE_BYTES
        for item in event.get('attachments', []):
            if 'content_base64' in item:
                continue
            sha, size = item.get('sha256'), item.get('size')
            if (not isinstance(sha, str) or len(sha) != 64 or set(sha) - set('0123456789abcdef')
                    or type(size) is not int or not 0 < size <= MAX_FILE_BYTES):
                raise ValueError('NATIVE_MEDIA_SOURCE_INVALID')
            path = self.state_path.parent / 'native-media' / sha
            if not path.is_file() or path.stat().st_size != size or not self._spool_valid(path, sha):
                raise ValueError('NATIVE_MEDIA_SOURCE_LOST')
            count = (size + CHUNK_BYTES - 1) // CHUNK_BYTES
            for route, adapter in self.bridge.adapters.items():
                with path.open('rb') as source:
                    for position in range(count):
                        raw = source.read(CHUNK_BYTES)
                        with self._db() as db:
                            sent = db.execute('SELECT 1 FROM host_media_chunk WHERE sha256=? AND route=? AND position=?',
                                              (sha, route, position)).fetchone()
                        if sent:
                            continue
                        adapter.publish_manifest({'contract': CONTRACT, 'op': 'media_chunk', 'sha256': sha,
                            'size': size, 'position': position, 'chunks': count, 'data': base64.b64encode(raw).decode('ascii')},
                            message_id='media-' + sha + '-' + str(position))
                        with self._db() as db:
                            db.execute('INSERT OR IGNORE INTO host_media_chunk VALUES(?,?,?)', (sha, route, position))

    def _flush_media(self):
        if not callable(self.media_provider):
            return
        from relay.protocol import digest
        from relay.gateway_paths import CONTRACT
        with self._db() as db:
            pending = db.execute('SELECT * FROM host_media ORDER BY checked_at,rowid LIMIT 20').fetchall()
        for row in pending:
            event = json.loads(row['body'])
            try:
                facts = self._prepare_media(event)
                self._publish_media_chunks({**event, **facts})
            except Exception as exc:
                self._media_failed(exc)
                if row['attempts'] + 1 < MEDIA_ATTEMPTS:
                    with self._db() as db:
                        db.execute('UPDATE host_media SET attempts=attempts+1,checked_at=? WHERE event_id=?',
                                   (time.time(), row['event_id']))
                    continue
                facts = {'attachments': [], 'media': event.get('media', []), 'media_state': 'failed'}
            payload = {"contract": CONTRACT, "op": "native_media", "event_id": event['event_id'],
                       "ext_msg_id": event['ext_msg_id'], "peer_id": event['peer_id'],
                       "channel": self.port.channel, "media_manifest_id": event['media_manifest_id'], **facts}
            fingerprint = digest(payload)
            try:
                if fingerprint != row['fingerprint']:
                    for adapter in self.bridge.adapters.values():
                        adapter.publish_manifest(payload, message_id=event['media_manifest_id'] + '-' + fingerprint)
            except Exception as exc:
                self._media_failed(exc)
                # Preserve the same immutable manifest for delivery, but let newer media make progress.
                with self._db() as db:
                    db.execute('UPDATE host_media SET checked_at=? WHERE event_id=?',
                               (time.time(),row['event_id']))
                continue
            with self._db() as db:
                if facts.get('media_state') in ('ready', 'chunked', 'failed'):
                    db.execute('DELETE FROM host_media WHERE event_id=?', (row['event_id'],))
                else:
                    db.execute('UPDATE host_media SET fingerprint=?,checked_at=?,body=? WHERE event_id=?',
                               (fingerprint, time.time(), json.dumps({**event, **facts}, ensure_ascii=False), row['event_id']))

    async def run_once(self):
        async with self._tick_lock:
            native_error = None
            try:
                await asyncio.to_thread(self._flush_native)
            except Exception as exc:
                # Receipts, cancels and downlink intake must not wait behind one native event.
                native_error = error_code(exc)
                log.warning('V2.2 native publication deferred (%s); receive-only until reconciled', native_error)
            try:
                if native_error is None:
                    result = await asyncio.to_thread(self.bridge.run_once)
                else:
                    receive = getattr(self.bridge, 'receive_only', None)
                    result = await asyncio.to_thread(receive) if callable(receive) else {
                        'processed':0,'receive_only':True,'errors':['RECEIVE_ONLY_UNAVAILABLE']}
            except Exception as exc:
                self._record_run(None, [] if native_error is None else ['NATIVE_FLUSH_FAILED:' + native_error], error_code(exc))
                raise
            if native_error is not None:
                result = {**result, 'errors': [*result.get('errors', []), 'NATIVE_FLUSH_FAILED:' + native_error]}
            self._record_run(result.get('processed'), result.get('errors', []), None)
            return result

    def _record_run(self, processed, errors, exception):
        self.last_run = {'at': time.time(), 'processed': processed, 'errors': list(errors)[:20], 'exception': exception}

    def status(self):
        last = self.last_run or {}
        if self._intake_ok:
            state = 'degraded' if last.get('errors') or last.get('exception') else 'ready'
        else:
            state = 'recovering' if self._intake_recovery is not None else 'blocked'
        return {'state': state, 'intake_block': self._intake_block,
                'intake_recovery': (self._intake_recovery or {}).get('code'),
                'checked_at': last.get('at'), 'processed': last.get('processed'),
                'errors': list(last.get('errors', [])), 'exception': last.get('exception'),
                'media_failures': self.media_failures, 'last_media_error': self.last_media_error,
                'last_poll_at': getattr(self.bridge, 'last_poll_at', None),
                'publication_errors': list(getattr(self.bridge, 'last_publication_errors', None) or [])}

    async def _run(self):
        while self._active:
            try:
                await self.run_once()
            except Exception as exc:
                log.warning('V2.2 collector work remains durable; retry on next tick (%s)', error_code(exc))
            if not self._active:
                break
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=1)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    async def start(self):
        if self._worker is not None and not self._worker.done():
            return
        if not self.legacy_inbox_disabled():
            raise RuntimeError('legacy_xunjia_inbox_must_be_disabled')
        self._active = True
        self._worker = asyncio.create_task(self._run(), name='xunjia-v22-collector')

    async def stop(self):
        self._active = False
        self._wake.set()
        if self._worker is not None:
            # Do not cancel a to_thread native invocation and pretend it never ran.
            try:
                await asyncio.wait_for(asyncio.shield(self._worker), timeout=STOP_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                # Keep the reference: start() must not run a second worker beside it.
                log.error('V2.2 collector worker still inside a native call; shutdown continues')
                return
            self._worker = None

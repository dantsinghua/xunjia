from datetime import datetime
import hashlib
import json
import logging
import sqlite3
import time

log = logging.getLogger('qtrade.ossbox.xunjia_v22')

class CommittedEventJournal:
    def _load_intake_faults(self):
        with self._lock:
            if not hasattr(self, '_intake_faults'):
                with self._db() as db:
                    self._intake_faults = {r['key']: json.loads(r['value']) for r in db.execute(
                        "SELECT key,value FROM host_meta WHERE key GLOB 'intake.fault:*'")}
                if self._intake_faults:
                    self._intake_ok = False
            return self._intake_faults

    def _intake_fault(self, code, *, event_id=None, proof=None):
        """Keep a durable witness for each retriable observation. A missing identity stays closed."""
        with self._lock:
            self._intake_ok = False
            key = 'intake.fault:' + ('event:' + event_id if proof is not None else 'blocked')
            value = proof if proof is not None else code
            try:
                self._load_intake_faults()
                previous=self._intake_faults.get(key)
                if proof is not None and previous is not None and previous!=proof:
                    if previous[:3]==proof[:3] and previous[4]==proof[4] and not all((previous[3],proof[3])):
                        value=[*proof[:3],previous[3] or proof[3],proof[4]]
                    else:
                        key,value='intake.fault:blocked','NATIVE_EVENT_IDENTITY_CONFLICT'
                self._intake_faults[key] = value
                with self._db() as db:
                    db.execute('INSERT OR REPLACE INTO host_meta VALUES(?,?)',(key,json.dumps(value)))
            except (OSError, sqlite3.OperationalError):
                # If host storage itself is unavailable, keep the in-process fence. The source
                # outbox also survives a process restart and must be replayed before any send.
                if not hasattr(self,'_intake_faults'):
                    self._intake_faults={'intake.fault:blocked':'INTAKE_STATE_UNREADABLE'}
                self._intake_faults[key] = value

    def _recover_intake(self):
        faults = self._load_intake_faults()
        if not faults or 'intake.fault:blocked' in faults:
            return False
        self._replay()
        if not self._replay_ready:
            return False
        with self._lock:
            # A later account or key generation cannot acknowledge the previous observation.
            for key, proof in tuple(faults.items()):
                if key == 'intake.fault:blocked':return False
                aid=proof[0]
                row = self.store.con.execute("""SELECT * FROM events_outbox WHERE target='ws'
                    AND event_id=? AND account_id=? AND channel=? AND event='message'""",
                    (key.removeprefix('intake.fault:event:'),aid,self.port.channel)).fetchone()
                if not row:return False
                payload = json.loads(row['payload_json'])
                if not self._verified_source(proof,row,payload):return False
                with self._db() as db:
                    cursor = int(db.execute("SELECT value FROM host_meta WHERE key='replayed_seq'").fetchone()[0])
                    installed = int(db.execute("SELECT value FROM host_meta WHERE key='installation_seq'").fetchone()[0])
                if row['seq']>cursor or not self.observe(event='message',payload=payload,account_id=aid,
                        event_id=row['event_id'],channel=row['channel'],now_ms=row['ts_ms'],
                        source_seq=row['seq'],historical=row['seq']<=installed):
                    return False
            if 'intake.fault:blocked' in faults or self.port._account() is None:return False
            if self.store.con.execute("SELECT 1 FROM events_outbox WHERE target='ws' AND seq>? LIMIT 1",(cursor,)).fetchone():
                self._replay_ready=False
                return False
            with self._db() as db:
                db.execute("DELETE FROM host_meta WHERE key GLOB 'intake.fault:*'")
            faults.clear()
            self._intake_ok = True
            return True

    def _verified_source(self,proof,row,payload):
        aid,uid,epoch,seq,original=proof
        account=self.port._account()
        return (account is not None and row['account_id']==aid==account['id']
                and uid==self.binding.account_uid==str(account['self_uid'])
                and epoch==self.port.identity_epoch==self.store.native_identity(aid).get('epoch',0)
                and (not seq or seq==row['seq']) and original==self._event_digest(payload))

    def _event_digest(self,payload):
        # QTrade's committed outbox supplies these binding fields on both live and replayed input.
        payload={'identity_epoch':self.port.identity_epoch,'native_account_uid':self.binding.account_uid,**payload}
        return hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()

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
        if current is None and epoch != 0:
            raise ValueError('session_reset_status_unavailable')
        if current is not None:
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

    def _event_sequence(self, source_seq, event_id):
        if source_seq or not event_id or not hasattr(self.store, 'con'):
            return source_seq
        row = self.store.con.execute("SELECT seq FROM events_outbox WHERE target='ws' AND event_id=?", (event_id,)).fetchone()
        return row['seq'] if row else 0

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
            source_seq = self._event_sequence(source_seq, event_id)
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
            if self.port.channel == 'qidian':
                data['reply'] = self._wire_reply(payload, row, bound)
            native_key = json.dumps([data['peer_id'], data['direction'], data['ext_msg_id']])
            text_hash = hashlib.sha256(data['text'].encode()).hexdigest()
            revoked = int(bool(row.get('revoked')))
            source_seq = self._event_sequence(source_seq, event_id)
            with self._lock, self._retention_guard(data) as live, self._db() as db:
                if not live:
                    return
                previous = db.execute('SELECT * FROM host_native WHERE native_key=?', (native_key,)).fetchone()
                if previous and source_seq and source_seq <= previous['outbox_seq']:
                    return True
                if previous and previous['text_hash'] == text_hash and previous['revoked'] == revoked:
                    db.execute('UPDATE host_native SET outbox_seq=MAX(outbox_seq,?) WHERE native_key=?', (source_seq, native_key))
                    return True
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
            return True
        except Exception as exc:
            self._intake_ok=False
            proof = None
            aid = (account_id or payload.get('account_id')) if isinstance(payload,dict) else None
            if (isinstance(exc,(OSError,sqlite3.OperationalError)) and isinstance(event_id,str) and event_id
                    and aid and aid==getattr(self.port,'account_id',None) and type(self.port.identity_epoch) is int):
                try:proof=[aid,self.binding.account_uid,self.port.identity_epoch,source_seq,self._event_digest(payload)]
                except (ValueError,TypeError,RecursionError):pass
            self._intake_fault(type(exc).__name__,event_id=event_id,proof=proof)
            log.error('V2.2 native intake failed; automatic native sending blocked')
            raise

    def _reply_source(self, resolved_message_id, row):
        """The quoted message row, only via resolved_message_id within the event's account/session/epoch."""
        if not isinstance(resolved_message_id, str) or not resolved_message_id:
            return None
        lookup = getattr(self.store, 'get_message', None)
        if not callable(lookup):
            return None
        source = lookup(resolved_message_id)
        if (not isinstance(source, dict) or source.get('account_id') != row['account_id']
                or source.get('session_id') != row['session_id']
                or source.get('identity_epoch', 0) != row['identity_epoch']
                or source.get('dir') not in ('in', 'out')):
            return None
        return source

    def _replay(self):
        self._replay_ready = False
        with self._db() as db:
            cursor = int(db.execute("SELECT value FROM host_meta WHERE key='replayed_seq'").fetchone()['value'])
            installed = int(db.execute("SELECT value FROM host_meta WHERE key='installation_seq'").fetchone()['value'])
        rows = self.store.con.execute("SELECT seq,event_id,event,account_id,channel,payload_json,ts_ms FROM events_outbox WHERE target='ws' AND seq>? ORDER BY seq LIMIT 200", (cursor,)).fetchall()
        for row in rows:
            payload=json.loads(row['payload_json'])
            proof=self._intake_faults.get('intake.fault:event:' + row['event_id'])
            if proof and not self._verified_source(proof,row,payload):return
            self.observe(event=row['event'], payload=payload, account_id=row['account_id'],
                channel=row['channel'], event_id=row['event_id'], now_ms=row['ts_ms'], historical=row['seq'] <= installed, source_seq=row['seq'])
            with self._db() as db:
                db.execute("UPDATE host_meta SET value=? WHERE key='replayed_seq'", (str(row['seq']),))
        position = rows[-1]['seq'] if rows else cursor
        self._replay_ready = self.store.con.execute(
            "SELECT 1 FROM events_outbox WHERE target='ws' AND seq>? LIMIT 1", (position,)).fetchone() is None

    def _bound_media_id(self, event, position, source, enhanced):
        # Older hosts projected the current message's locally assigned MediaStore
        # id. Prove that association from the native message, never from an id
        # alone. The media bytes/row may have expired; that is still pending.
        lookup = getattr(self.store, 'get_message', None)
        if not callable(lookup) or type(enhanced.get('media_id')) is not int or enhanced['media_id'] <= 0:
            return False
        row = lookup(event.get('native_message_id'))
        account = self.port._account()
        if not isinstance(row, dict) or not account:
            return False
        if (row.get('id') != event.get('native_message_id')
                or row.get('account_id') != account['id']
                or str(account.get('self_uid')) != self.binding.account_uid
                or row.get('ext_msg_id') != event.get('ext_msg_id')
                or row.get('channel') != event.get('channel')
                or row.get('identity_epoch', 0) != event.get('identity_epoch')
                or row.get('dir') != event.get('direction')
                or row.get('session_id') != event.get('session', {}).get('id')
                or row.get('type') != event.get('type')
                or row.get('text') != event.get('text')
                or type(row.get('ts_ms')) not in (int, float)
                or row['ts_ms'] / 1000 != event.get('occurred_at')):
            return False
        try:
            media = json.loads(row['media_json'])
        except (KeyError, TypeError, ValueError):
            return False
        if not isinstance(media, list) or len(media) != len(event['media']):
            return False
        current = media[position]
        return (isinstance(current, dict)
                and type(current.get('media_id')) is int
                and current['media_id'] == enhanced['media_id']
                and all(current.get(k) == v for k, v in source.items() if k != 'state'))

    def _canonical_out(self, data):
        from relay.protocol import digest, ProtocolError
        frozen = self.ledger.frozen_out(data['event_id'])
        original = {k: v for k, v in frozen.items() if k != 'source_command_id'}
        supplied = {k: v for k, v in data.items() if k != 'source_command_id'}
        if supplied == original:
            return original
        derived = {'media', 'media_state', 'media_manifest_id'}
        manifest = 'native-media-' + digest([self.binding.account_uid, self.port.channel, data['event_id']])
        if (supplied.get('media_manifest_id') != manifest
                or supplied.get('media_state') not in ('pending', 'ready', 'chunked')
                or {k: v for k, v in supplied.items() if k not in derived}
                != {k: v for k, v in original.items() if k not in derived}):
            raise ProtocolError('NATIVE_HOST_FACT_CONFLICT')
        before, after = original.get('media'), supplied.get('media')
        if not isinstance(before, list) or not before or not isinstance(after, list) or len(before) != len(after):
            raise ProtocolError('NATIVE_HOST_MEDIA_REFERENCE_CONFLICT')
        for position, (source, enhanced) in enumerate(zip(before, after)):
            # Only the provider's derived state/hash/size may be added. Existing
            # hashes, sizes and every native reference remain immutable.
            if (not isinstance(source, dict) or not isinstance(enhanced, dict)
                    or any(enhanced.get(k) != v for k, v in source.items() if k != 'state')
                    or set(enhanced) - set(source) - {'state', 'sha256', 'size', 'media_id'}):
                raise ProtocolError('NATIVE_HOST_MEDIA_REFERENCE_CONFLICT')
            if ('media_id' in enhanced and 'media_id' not in source
                    and not self._bound_media_id(original, position, source, enhanced)):
                raise ProtocolError('NATIVE_HOST_MEDIA_REFERENCE_CONFLICT')
        return original

    def _flush_out(self, data):
        from relay.protocol import digest
        canonical = self._canonical_out(data)
        with self._lock, self._retention_guard(canonical) as live, self._db() as db:
            if not live:
                return
            if canonical.get('media'):
                media = dict(data)
                media['media_manifest_id'] = 'native-media-' + digest(
                    [self.binding.account_uid, self.port.channel, canonical['event_id']])
                db.execute('INSERT OR IGNORE INTO host_media(event_id,body) VALUES(?,?)',
                           (canonical['event_id'], json.dumps(media, ensure_ascii=False)))
            # Recover a proven legacy enhancement without touching receiver facts
            # or any published/ACK state. The media work is durable separately.
            db.execute('UPDATE host_event SET body=? WHERE event_id=?',
                       (json.dumps(canonical, ensure_ascii=False), canonical['event_id']))
        self.bridge.publish_native(canonical, historical=canonical.get('historical', False))
        with self._db() as db:
            db.execute('UPDATE host_event SET published=1 WHERE event_id=?', (canonical['event_id'],))

    def _frozen_media_facts(self, event):
        """Read the original snapshot without extending any attachment's retention."""
        import base64
        from relay.gateway_paths import CHUNK_BYTES, MAX_FILE_BYTES

        items = event.get('attachments')
        state = event.get('media_state')
        if state == 'pending' and items == []:
            return {key: event[key] for key in ('attachments', 'media', 'media_state')}
        if state not in ('ready', 'chunked') or not isinstance(items, list) or not items or self.retention_owner is None:
            return None
        required = set()
        for item in items:
            sha, size = item.get('sha256'), item.get('size')
            if (not isinstance(sha, str) or len(sha) != 64 or set(sha) - set('0123456789abcdef')
                    or type(size) is not int or not 0 < size <= MAX_FILE_BYTES):
                return None
            if 'content_base64' in item:
                encoded = item['content_base64']
                if not isinstance(encoded, str) or len(encoded) != 4 * ((size+2)//3):
                    return None
                try: raw = base64.b64decode(encoded, validate=True)
                except ValueError: return None
                if len(raw) != size or hashlib.sha256(raw).hexdigest() != sha:
                    return None
                required.add((sha, 'event', event['event_id']))
            else:
                path = self.state_path.parent / 'native-media' / sha
                if state != 'chunked' or path.is_symlink() or not path.is_file() or path.stat().st_size != size:
                    return None
                with path.open('rb') as stream:
                    if hashlib.file_digest(stream, 'sha256').hexdigest() != sha:
                        return None
                required.update((sha, 'manifest', f'media-{sha}-{pos}') for pos in range((size+CHUNK_BYTES-1)//CHUNK_BYTES))
        with self._retention_guard(event) as live:
            if not live: return None
            with self.retention_owner.db() as db:
                refs = self.retention_owner.media_refs(db, source='event:'+event['event_id'])
            now_ms = int(time.time()*1000)
            authorized = {(ref['sha256'],ref['target_kind'],ref['target_id']) for ref in refs
                          if self.retention_owner.media_live(ref,now_ms)}
            if not required <= authorized: return None
        return {key: event[key] for key in ('attachments', 'media', 'media_state')}

    def _flush_native(self):
        if not self.legacy_inbox_disabled() or self.port._account() is None:
            return
        self._load_intake_faults()
        if self._intake_ok:
            self._replay()
        elif not self._recover_intake():
            return
        if not self._replay_ready:
            return
        if self.retention_owner is not None:
            self.retention_owner.cleanup(int(time.time() * 1000))
        with self._db() as db:
            rows = db.execute("SELECT event_id,body FROM host_event WHERE published=0 "
                "AND COALESCE(json_extract(body,'$._retention_expired'),0)=0 ORDER BY rowid LIMIT 200").fetchall()
        for row in rows:
            data = json.loads(row['body'])
            account = self.port._account()
            identity = getattr(self.store, 'native_identity', lambda _: {})(account['id']) if account else {}
            if (data.get('native_account_uid') != self.binding.account_uid
                    or data.get('identity_epoch') != identity.get('epoch', 0)
                    or data.get('channel') != self.port.channel):
                # Preserve unverifiable pre-upgrade work without replaying it as a new login.
                self._intake_fault('NATIVE_PENDING_IDENTITY_UNVERIFIED')
                log.error('Native pending identity is unverified; automatic sending blocked')
                return
            if data.get('direction') == 'out':
                self._flush_out(data)
                continue
            facts = None
            if data.get('media') and (callable(self.media_provider) or data.get('media_manifest_id')):
                if callable(self.media_provider):
                    try: facts = self._prepare_media(data)
                    except Exception as exc: self._defer_media(exc)
                if facts is None:
                    self._media_publication_pending=True
                    if data.get('media_manifest_id'):
                        facts=self._frozen_media_facts(data)
                        if facts is None:continue
                    else:
                        facts={'attachments':[],'media':data['media'],'media_state':'pending'}
            with self._retention_guard(data) as live:
                if not live:
                    continue
                if facts is not None:
                    from relay.protocol import digest
                    if data.get('media_manifest_id'):
                        # A failed first publication already froze this snapshot.
                        # Refill bytes only; pending/ready transitions use native_media.
                        if self.retention_owner is not None:
                            with self.retention_owner.db() as db:
                                refs = self.retention_owner.media_refs(db, source='event:' + data['event_id'])
                            required = {r['sha256'] for r in refs if r['target_kind'] == 'event'}
                            available = {item['sha256']: item for item in facts.get('attachments', [])}
                            for item in data.get('attachments', []):
                                fresh = available.get(item['sha256'], {})
                                if item['sha256'] in required and 'content_base64' in fresh:
                                    item['content_base64'] = fresh['content_base64']
                            if not required <= {item['sha256'] for item in data.get('attachments', []) if 'content_base64' in item}:
                                continue
                    else:
                        data.update(facts)
                        data['media_manifest_id'] = 'native-media-' + digest([self.binding.account_uid, self.port.channel, data['event_id']])
                    with self._db() as db:
                        db.execute('INSERT OR IGNORE INTO host_media(event_id,body) VALUES(?,?)',
                                   (data['event_id'], json.dumps(data, ensure_ascii=False)))
                        db.execute('UPDATE host_event SET body=? WHERE event_id=?',
                                   (json.dumps(data, ensure_ascii=False), data['event_id']))
            # Shared body/execution locks must never be acquired under the host lock.
            if facts is not None:
                self._restore_inline_event(data, facts)
                try:self._network_publication(self._publish_media_chunks,data)
                except Exception as exc:self._defer_media(exc)
            self.bridge.publish_native(data, historical=data.get('historical', False))
            with self._retention_guard(data) as live, self._db() as db:
                db.execute('UPDATE host_event SET published=1 WHERE event_id=?', (row['event_id'],))
        try:
            self._network_publication(self._flush_media)
        except Exception as exc:
            # Media is journaled independently; downlink readiness still verifies all native facts.
            self._defer_media(exc)

    def _defer_media(self,exc):
        from relay.protocol import ProtocolError
        from server.file_gateway_transport import CollectorNotReady
        if (isinstance(exc,(ProtocolError,CollectorNotReady))
                or isinstance(exc,sqlite3.DatabaseError) and not isinstance(exc,sqlite3.OperationalError)):
            raise exc
        self._media_publication_pending=True
        log.warning('Media backfill deferred (%s)',type(exc).__name__)

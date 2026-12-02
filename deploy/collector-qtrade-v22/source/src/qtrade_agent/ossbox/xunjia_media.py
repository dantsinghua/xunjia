import hashlib
import json
import time

_SAVE_CURSOR = 'INSERT INTO host_meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value'

def _cursor_page(db, key, query):
    cursor = db.execute('SELECT value FROM host_meta WHERE key=?', (key,)).fetchone()
    position = int(cursor[0]) if cursor else 0
    rows = db.execute(query, (position,)).fetchall()
    return db.execute(query, (0,)).fetchall() if not rows and position else rows

def _restore_inline(attachments, available):
    inline = []
    for item in attachments:
        fresh = available.get(item['sha256'], {})
        if 'content_base64' in fresh:
            item['content_base64'] = fresh['content_base64']
            inline.append(item)
    return inline

class MediaPublication:
    def _prepare_media(self, event):
        owner = self.retention_owner
        before = owner.media_generations(event) if owner else None
        facts = self.media_provider(event)
        with self._retention_guard(event) as live:
            if not live:
                return None
            if owner:
                if before != owner.media_generations(event):
                    return None
                import base64
                from relay.gateway_paths import CHUNK_BYTES, MAX_FILE_BYTES
                # Validate bytes before registering them or touching a spool.
                for item in facts.get('attachments', []):
                    sha = item['sha256']
                    if (not isinstance(sha, str) or len(sha) != 64 or set(sha) - set('0123456789abcdef')
                            or type(item.get('size')) is not int or not 0 < item['size'] <= MAX_FILE_BYTES):
                        raise ValueError('NATIVE_MEDIA_SOURCE_INVALID')
                    raw = (base64.b64decode(item['content_base64'], validate=True)
                           if 'content_base64' in item else facts.get('_media_blobs', {}).get(sha))
                    if raw is not None and (hashlib.sha256(raw).hexdigest() != sha or len(raw) != item['size']):
                        raise ValueError('NATIVE_MEDIA_HASH_MISMATCH')
                    path = self.state_path.parent / 'native-media' / sha
                    if path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() != sha:
                        raise ValueError('NATIVE_MEDIA_SPOOL_CORRUPT')
                inline = [item for item in facts.get('attachments', []) if 'content_base64' in item]
                with self._db() as db:
                    original = db.execute('SELECT published,body FROM host_event WHERE event_id=?', (event['event_id'],)).fetchone()
                if original and json.loads(original['body']).get('media_manifest_id'):
                    original_hashes = {item['sha256'] for item in json.loads(original['body']).get('attachments', [])}
                    inline = [item for item in inline if item['sha256'] in original_hashes]
                if inline and owner.register_media(event, inline, 'event', event['event_id'], int(time.time() * 1000)) is None:
                    return None
                for item in facts.get('attachments', []):
                    if 'content_base64' in item:
                        continue
                    for position in range((item['size'] + CHUNK_BYTES - 1) // CHUNK_BYTES):
                        if owner.register_media(event, [item], 'manifest', 'media-' + item['sha256'] + '-' + str(position),
                                                int(time.time() * 1000)) is None:
                            return None
            return self._store_media_facts(event, facts)

    def _store_media_facts(self, event, facts):
        blobs = facts.pop('_media_blobs', {})
        root = self.state_path.parent / 'native-media'
        for sha, raw in blobs.items():
            if not isinstance(raw, bytes) or hashlib.sha256(raw).hexdigest() != sha:
                raise ValueError('NATIVE_MEDIA_HASH_MISMATCH')
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = root / sha
            if path.exists():
                if hashlib.sha256(path.read_bytes()).hexdigest() != sha:
                    raise ValueError('NATIVE_MEDIA_SPOOL_CORRUPT')
            else:
                temporary = root / (sha + '.pending')
                with temporary.open('wb') as out:
                    out.write(raw); out.flush()
                    import os
                    os.fsync(out.fileno())
                temporary.replace(path)
                path.chmod(0o600)
                directory_fd = os.open(root, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        # Spool existence is not a new acquisition or authority to extend a TTL.
        previous = event.get('attachments', [])
        if facts.get('media_state') == 'pending' and previous and len(previous) == len(event.get('media', [])):
            valid = True
            if self.retention_owner is not None:
                with self.retention_owner.db() as db:
                    refs = self.retention_owner.media_refs(db, source='event:' + event['event_id'])
                live_hashes = {r['sha256'] for r in refs if self.retention_owner.media_live(r, int(time.time() * 1000))}
                valid = all(item.get('sha256') in live_hashes for item in previous)
            for item in previous:
                if item.get('content_base64'):
                    continue
                sha = item.get('sha256', '')
                path = root / sha if len(sha) == 64 and not set(sha) - set('0123456789abcdef') else None
                if path is None or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != sha:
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
            if not path.is_file() or path.stat().st_size != size or hashlib.sha256(path.read_bytes()).hexdigest() != sha:
                raise ValueError('NATIVE_MEDIA_SOURCE_LOST')
            count = (size + CHUNK_BYTES - 1) // CHUNK_BYTES
            for route, adapter in self.bridge.adapters.items():
                with path.open('rb') as source:
                    for position in range(count):
                        raw = source.read(CHUNK_BYTES)
                        with self._db() as db:
                            sent = db.execute('SELECT 1 FROM host_media_chunk WHERE sha256=? AND route=? AND position=?',
                                              (sha, route, position)).fetchone()
                        if sent and self.retention_owner is None:
                            continue
                        payload = {'contract': CONTRACT, 'op': 'media_chunk', 'sha256': sha,
                            'size': size, 'position': position, 'chunks': count, 'data': base64.b64encode(raw).decode('ascii')}
                        self._publish_media_manifest(adapter, event, payload, 'media-' + sha + '-' + str(position), [item])
                        with self._db() as db:
                            db.execute('INSERT OR IGNORE INTO host_media_chunk VALUES(?,?,?)', (sha, route, position))

    def _publish_media_manifest(self, adapter, event, payload, identity, attachments):
        if self.retention_owner is None:
            return adapter.publish_manifest(payload, message_id=identity)
        with self._retention_guard(event) as live:
            if not live:
                return
            refs = self.retention_owner.register_media(event, attachments, 'manifest', identity, int(time.time() * 1000))
            if refs is None:
                return
            if not attachments:
                with self.retention_owner.db() as db:
                    row = db.execute('SELECT * FROM host_retention WHERE source=?', ('event:' + event['event_id'],)).fetchone()
                    deadline, _ = self.retention_owner.record_source(db, 'manifest:' + identity,
                        row['source_ts_ms'], row['session_id'], int(time.time() * 1000), upper=row['deadline_ms'])
                self.retention_owner._register_shared({'manifest:' + identity: self.retention_owner._wire_deadline(deadline)},
                                                       int(time.time() * 1000))
        from relay.protocol import envelope
        from relay.gateway_paths import HISTORY_SECONDS
        now = adapter.clock()
        data = envelope(adapter.binding, 'manifest', payload, message_id=identity,
                        created_at=now, expires_at=now + HISTORY_SECONDS)
        with adapter.store.db() as db:
            old = db.execute('SELECT blob FROM tx_packet WHERE scope=? AND id=?', (adapter.store.scope, identity)).fetchone()
            restoring = adapter.store.media_restore_needed(db, identity, data)
        if old is not None:
            if restoring and refs:
                adapter.store.packet(identity, data, adapter.codec, retained_media_refs=refs)
            return identity
        return adapter.publish_manifest(payload, message_id=identity, retained_media_refs=refs)

    def _restore_inline_event(self, event, facts):
        """Fill only the original attachment bytes; SDK verifies original hash/proof."""
        if self.retention_owner is None:
            return
        available = {item['sha256']: item for item in facts.get('attachments', [])}
        with self._db() as db:
            row = db.execute('SELECT body FROM host_event WHERE event_id=?', (event['event_id'],)).fetchone()
        if row is None:
            return
        original = json.loads(row[0])
        inline = _restore_inline(original.get('attachments', []), available)
        if not inline:
            return
        from relay.protocol import digest
        # Deferred outgoing facts have no tx_event until their existing fence resolves.
        # Refill the authenticated original fact, without publishing or changing state.
        with self.ledger._db() as db:
            deferred = db.execute('''SELECT d.data,o.fingerprint FROM rx_deferred d
                JOIN rx_replica_owner o ON o.scope=d.scope AND o.event_id=d.event_id
                WHERE d.scope=? AND d.event_id=?''', (self.ledger.scope, event['event_id'])).fetchone()
        if deferred:
            value = json.loads(deferred['data'])
            _restore_inline(value.get('attachments', []), available)
            if (value != json.loads(deferred['data'])
                    and digest({k: v for k, v in value.items() if k != 'source_command_id'}) == deferred['fingerprint']):
                self.ledger.stage_out(value, self.bridge.echo_wait_seconds)
        for adapter in self.bridge.adapters.values():
            with adapter.store.db() as db:
                saved = db.execute('SELECT data,original_hash FROM tx_event WHERE scope=? AND id=?',
                                   (adapter.store.scope, event['event_id'])).fetchone()
                packet = db.execute('SELECT blob FROM tx_packet WHERE scope=? AND id=?',
                                    (adapter.store.scope, 'event-' + event['event_id'])).fetchone()
            if saved is None or packet is None:
                continue
            payload = json.loads(saved['data'])
            _restore_inline(payload.get('attachments', []), available)
            if digest({k: v for k, v in payload.items() if k != 'source_seq'}) != saved['original_hash']:
                continue
            with self._retention_guard(event) as live:
                if not live:
                    continue
                refs = self.retention_owner.register_media(event, inline, 'event', event['event_id'], int(time.time() * 1000))
            if refs:
                data = adapter._event_envelope(payload)
                with adapter.store.db() as db:
                    restoring = adapter.store.media_restore_needed(db, 'event-' + event['event_id'], data)
                if restoring:
                    adapter.store.packet('event-' + event['event_id'], data, adapter.codec, retained_media_refs=refs)
                with self._retention_guard(event) as live:
                    if live:
                        with self._db() as db:
                            db.execute('UPDATE host_event SET body=? WHERE event_id=? AND body=?',
                                       (json.dumps(original, ensure_ascii=False), event['event_id'], row[0]))

    def _flush_media(self):
        if self.retention_owner is not None:
            self.retention_owner.cleanup(int(time.time() * 1000))
        if not callable(self.media_provider):
            return
        from relay.protocol import digest
        # Upgrade completed hosts whose old implementation deleted the ready queue.
        # Persist the scan position so a large retained journal is visited fairly.
        if self.retention_owner is not None:
            with self.retention_owner.lock(), self._db() as db:
                observed = _cursor_page(db, 'media.observe_cursor', """SELECT rowid AS event_rowid,event_id,body FROM host_event WHERE rowid>?
                    AND published=1 AND COALESCE(json_extract(body,'$._retention_expired'),0)=0
                    AND json_array_length(body,'$.media')>0 ORDER BY rowid LIMIT 20""")
                for row in observed:
                    event = json.loads(row['body'])
                    if not event.get('media_manifest_id'):
                        continue
                    payload = self._media_payload(event, {key: event[key] for key in ('attachments', 'media', 'media_state')})
                    db.execute('INSERT OR IGNORE INTO host_media(event_id,body,fingerprint) VALUES(?,?,?)',
                               (row['event_id'], row['body'], digest(payload)))
                if observed:
                    db.execute(_SAVE_CURSOR, ('media.observe_cursor', str(observed[-1]['event_rowid'])))
        with self._db() as db:
            if self.retention_owner is None:
                pending = db.execute("SELECT * FROM host_media WHERE COALESCE(json_extract(body,'$._retention_expired'),0)=0 "
                    "ORDER BY checked_at,rowid LIMIT 20").fetchall()
            else:
                pending = _cursor_page(db, 'media.poll_cursor', """SELECT rowid AS media_rowid,* FROM host_media WHERE rowid>?
                    AND COALESCE(json_extract(body,'$._retention_expired'),0)=0 ORDER BY rowid LIMIT 20""")
                if pending:
                    db.execute(_SAVE_CURSOR, ('media.poll_cursor', str(pending[-1]['media_rowid'])))
        for row in pending:
            try:
                self._flush_media_row(row)
            except Exception as exc:
                # Keep the failed record for retry. The host propagates lost permission and ledger errors.
                self._defer_media(exc)

    def _flush_media_row(self, row):
        from relay.protocol import digest
        event = json.loads(row['body'])
        with self._db() as db:
            db.execute('UPDATE host_media SET checked_at=? WHERE event_id=?', (time.time(), row['event_id']))
        facts = self._prepare_media(event)
        if facts is None:
            return
        self._restore_inline_event(event, facts)
        completed = bool(self.retention_owner is not None and row['fingerprint']
                         and event.get('media_state') in ('ready', 'chunked'))
        if completed:
            # Restore the retained immutable snapshot, never today's canonical projection.
            available = {item['sha256']: item for item in facts.get('attachments', [])}
            restored = json.loads(row['body'])
            _restore_inline(restored.get('attachments', []), available)
            facts = {key: restored[key] for key in ('attachments', 'media', 'media_state')}
            if digest(self._media_payload(event, facts)) != row['fingerprint']:
                return
            with self.retention_owner.db() as db:
                refs = self.retention_owner.media_refs(db, source='event:' + event['event_id'])
            live = {r['sha256'] for r in refs if self.retention_owner.media_live(r, int(time.time() * 1000))}
            if not {item['sha256'] for item in facts['attachments']} <= live:
                return
        with self._retention_guard(event) as live:
            if not live:
                return
        self._publish_media_chunks({**event, **facts})
        payload = self._media_payload(event, facts)
        fingerprint = digest(payload)
        if fingerprint != row['fingerprint'] or completed:
            inline = [item for item in facts.get('attachments', []) if 'content_base64' in item]
            for adapter in self.bridge.adapters.values():
                self._publish_media_manifest(adapter, event, payload, event['media_manifest_id'] + '-' + fingerprint, inline)
        with self._retention_guard(event) as live:
            if not live:
                return
            with self._db() as db:
                if self.retention_owner is None and facts.get('media_state') in ('ready', 'chunked'):
                    db.execute('DELETE FROM host_media WHERE event_id=?', (row['event_id'],))
                else:
                    db.execute('UPDATE host_media SET fingerprint=?,checked_at=?,body=? WHERE event_id=?',
                               (fingerprint, time.time(), json.dumps({**event, **facts}, ensure_ascii=False), row['event_id']))

    def _media_payload(self, event, facts):
        from relay.gateway_paths import CONTRACT
        return {"contract": CONTRACT, "op": "native_media", "event_id": event['event_id'],
                "ext_msg_id": event['ext_msg_id'], "peer_id": event['peer_id'],
                "channel": self.port.channel, "media_manifest_id": event['media_manifest_id'], **facts}

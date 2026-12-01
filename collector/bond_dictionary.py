"""Resolve only observed bond identifiers; unknown identities remain pending.

External dictionaries are read-only. The one worker writes validated names to
the existing quote dictionary without blocking the WebSocket receive loop.
"""
from __future__ import annotations
import asyncio
import datetime as dt
from contextlib import suppress
import json
import os
from pathlib import Path
import time

# 保留原字典入口；resolver 和 worker 均通过本模块取得可注入的数据来源。
from .bond_dictionary_sources import (
    _FIELDS, DictionaryError, JsonDictionary, MySQLDictionary, identifiers,
    normalize_rows, normalized_row, private_file, valid_uni,
)

# A bond the source answered without, this many times, is retried hourly instead.
MISSING_FAST_ATTEMPTS = 10
MISSING_RETRY_SECONDS = 3600


def fetch_innodealing(ids, cookie, device_id, *, client_factory=None):
    ids = identifiers(ids, maximum=100)
    if not ids:
        return []
    if not isinstance(cookie, str) or not cookie.strip() or not isinstance(device_id, str) or not device_id.strip():
        raise DictionaryError('DICTIONARY_CREDENTIALS_MISSING')
    import httpx
    from collector.qb_gateway import API, FE_VER
    from collector.qb_sign import sign_params
    from relay.site_egress import httpx_request
    url = API.rstrip('/') + '/onshore-bond-basic/api/bond/filter/simple/v3/onshore/batch'
    headers = {'Cookie': cookie, 'Content-Type': 'text/plain',
               'Origin': 'https://web.innodealing.com', 'Referer': 'https://web.innodealing.com/'}
    url, headers, extensions = httpx_request(url, headers)
    options = {'extensions': extensions} if extensions else {}
    with (client_factory or httpx.Client)(proxy=None, timeout=15, verify=True, trust_env=False) as client:
        response = client.post(url, params=sign_params({}, device_id, FE_VER), headers=headers,
                               content=json.dumps({'bondUniCodes': ids}, separators=(',', ':')), **options)
        response.raise_for_status()
        try:
            body = response.json()
        except (ValueError, TypeError):
            raise DictionaryError('DICTIONARY_RESPONSE_INVALID') from None
    if not isinstance(body, dict) or type(body.get('code')) not in (int, float) or body['code'] != 0:
        raise DictionaryError('DICTIONARY_RESPONSE_REJECTED')
    rows = body.get('datas') if body.get('datas') is not None else body.get('data')
    return normalize_rows(rows, ids)


def load_external(path, *, connect=None):
    path = Path(path)
    try:
        value = json.loads(private_file(path, maximum=65536))
    except (ValueError, TypeError):
        raise DictionaryError('DICTIONARY_CONFIG_INVALID') from None
    if not isinstance(value, dict):
        raise DictionaryError('DICTIONARY_CONFIG_INVALID')
    if value.get('source') == 'json' and set(value) == {'source', 'file'}:
        if not isinstance(value['file'], str) or not value['file']:
            raise DictionaryError('DICTIONARY_CONFIG_INVALID')
        return JsonDictionary(path.parent / value['file'])
    if value.get('source') == 'mysql' and set(value) == {'source', 'connection', 'table', 'columns'}:
        return MySQLDictionary(value, path.parent, connect=connect)
    raise DictionaryError('DICTIONARY_CONFIG_INVALID')


class DictionaryResolver:
    def __init__(self, cookie, device_id, *, external=None, fetch=None):
        self.cookie, self.device_id = cookie, device_id
        self.external, self.fetch = external, fetch or fetch_innodealing

    def resolve(self, ids):
        ids = identifiers(ids, maximum=100)
        rows = normalize_rows(self.external.lookup(ids), ids) if self.external is not None else []
        found = {row['bond_uni_code']: row for row in rows}
        missing = [uni for uni in ids if uni not in found]
        if missing:
            try:
                fetched = normalize_rows(self.fetch(missing, self.cookie, self.device_id), missing)
            except Exception:
                if not found:
                    raise
                fetched = []
            found.update((row['bond_uni_code'], row) for row in fetched)
        return [found[uni] for uni in ids if uni in found]


def resolver_from_env(cookie, device_id, environ=None):
    environ = os.environ if environ is None else environ
    mode, config = environ.get('QB_DICTIONARY_SOURCE', ''), environ.get('QB_DICTIONARY_CONFIG', '')
    if not mode:
        if config:
            raise DictionaryError('DICTIONARY_EXPLICIT_MODE_REQUIRED')
        return None
    if mode != 'innodealing':
        raise DictionaryError('DICTIONARY_SOURCE_INVALID')
    if not cookie or not device_id:
        raise DictionaryError('DICTIONARY_CREDENTIALS_MISSING')
    external = load_external(config) if config else None
    return DictionaryResolver(cookie, device_id, external=external)


def load_pending_ids(store, *, since=None, limit=10000):
    """Recover current-day unknown IDs from bounded recent real rows, not history."""
    if type(limit) is not int or not 1 <= limit <= 10000:
        raise DictionaryError('DICTIONARY_RECOVERY_LIMIT_INVALID')
    since = dt.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) if since is None else since
    if not isinstance(since, dt.datetime):
        raise DictionaryError('DICTIONARY_RECOVERY_WINDOW_INVALID')
    found = set()
    with store._lock:
        store.conn.ping(reconnect=True)
        with store.conn.cursor() as cursor:
            for table in ('qb_live_best_quote', 'qb_live_trade'):
                remaining = limit - len(found)
                if not remaining:
                    break
                # Bound the inner primary-key scan before filtering time or names.
                sql = ('SELECT DISTINCT q.bond_uni_code FROM (SELECT bond_uni_code,capture_time FROM ' + table
                       + ' ORDER BY id DESC LIMIT %s) q LEFT JOIN qb_bond_dict d ON d.bond_uni_code=q.bond_uni_code '
                       'WHERE q.capture_time >= %s AND (d.bond_uni_code IS NULL OR d.bond_code IS NULL '
                       "OR TRIM(d.bond_code)='' OR d.bond_code IN ('—','-') OR d.bond_code LIKE %s "
                       "OR d.bond_short_name IS NULL OR TRIM(d.bond_short_name)='' OR d.bond_short_name LIKE %s) LIMIT %s")
                cursor.execute(sql, (limit, since, 'UNI%', '未入字典%', remaining))
                for row in cursor.fetchall():
                    uni = row.get('bond_uni_code') if isinstance(row, dict) else row[0]
                    if valid_uni(uni):
                        found.add(uni)
    return sorted(found)[:limit]


async def _finish_io(call, *args):
    task = asyncio.create_task(asyncio.to_thread(call, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # 线程不能随协程一起取消。重复 close 或取消等待者都要等正在使用数据库的操作退出。
        while not task.done():
            with suppress(asyncio.CancelledError):
                await asyncio.wait((task,))
        with suppress(Exception, asyncio.CancelledError):
            task.result()
        raise


class DictionaryWorker:
    def __init__(self, resolver, store, *, update=None, interval=1.0, retry_seconds=5, max_pending=10000):
        if not callable(getattr(resolver, 'resolve', None)) or interval < 0 or retry_seconds < 0 or not 1 <= max_pending <= 10000:
            raise DictionaryError('DICTIONARY_WORKER_CONFIG_INVALID')
        self.resolver, self.store, self.update = resolver, store, update
        self.interval, self.retry_seconds, self.max_pending = interval, retry_seconds, max_pending
        self.pending, self.known = set(), set()
        self._due, self._attempts, self._misses = {}, {}, {}
        self._event, self._lock = asyncio.Event(), asyncio.Lock()
        self.task, self._closed = None, False
        self.resolved, self.failures = 0, 0

    def enqueue(self, uni):
        if self._closed or not valid_uni(uni) or uni in self.known or uni in self.pending:
            return False
        if len(self.pending) >= self.max_pending:
            return False  # The real quote remains stored; later frames may enqueue it.
        self.pending.add(uni)
        self._event.set()
        return True

    def _process(self, batch):
        store = self.store
        with store._lock:
            store.conn.ping(reconnect=True)
            with store.conn.cursor() as cursor:
                cursor.execute('SELECT ' + ','.join(_FIELDS) + ' FROM qb_bond_dict WHERE bond_uni_code IN ('
                               + ','.join(['%s'] * len(batch)) + ')', tuple(batch))
                existing = cursor.fetchall()
        # batch 已由 enqueue 校验并去重；同一批历史行共用一个成员集合。
        requested = set(batch)
        known = set()
        for raw in existing:
            value = raw if isinstance(raw, dict) else dict(zip(_FIELDS, raw))
            try:
                known.add(normalized_row(value, requested)['bond_uni_code'])
            except DictionaryError:
                pass  # Historical empty/placeholder entries remain unresolved.
        missing = [uni for uni in batch if uni not in known]
        rows = normalize_rows(self.resolver.resolve(missing), missing) if missing else []
        if rows:
            with store._lock:
                store.conn.ping(reconnect=True)
                store.conn.begin()
                try:
                    with store.conn.cursor() as cursor:
                        cursor.executemany('INSERT INTO qb_bond_dict (' + ','.join(_FIELDS) + ') VALUES (%s,%s,%s,%s) '
                                           'ON DUPLICATE KEY UPDATE bond_code=VALUES(bond_code),bond_short_name=VALUES(bond_short_name),'
                                           'com_short_name=COALESCE(VALUES(com_short_name),com_short_name)',
                                           [[row[key] for key in _FIELDS] for row in rows])
                    store.conn.commit()
                except BaseException:
                    store.conn.rollback()
                    raise
        known.update(row['bond_uni_code'] for row in rows)
        return known, len(rows)

    async def run_once(self):
        async with self._lock:
            now = time.monotonic()
            batch = sorted(uni for uni in self.pending if self._due.get(uni, 0) <= now)[:100]
            if not batch or self._closed:
                return False
            answered = True
            try:
                known, written = await _finish_io(self._process, batch)
            except Exception:
                self.failures += 1
                known, written = set(), 0
                answered = False
            self.known.update(known)
            self.pending.difference_update(known)
            self.resolved += written
            for uni in batch:
                if uni in known:
                    self._due.pop(uni, None)
                    self._attempts.pop(uni, None)
                    self._misses.pop(uni, None)
                else:
                    attempt = min(self._attempts.get(uni, 0) + 1, 5)
                    self._attempts[uni] = attempt
                    misses = self._misses.get(uni, 0) + answered
                    self._misses[uni] = misses
                    delay = (MISSING_RETRY_SECONDS if misses >= MISSING_FAST_ATTEMPTS
                             else min(60, self.retry_seconds * 2 ** (attempt - 1)))
                    self._due[uni] = time.monotonic() + delay
            if self.update:
                with suppress(Exception):
                    self.update(dictionary_pending=len(self.pending), dictionary_resolved=self.resolved, dictionary_failures=self.failures)
            return True

    def start(self):
        if self._closed:
            raise DictionaryError('DICTIONARY_WORKER_CLOSED')
        if self.task is None:
            self.task = asyncio.create_task(self._run(), name='innodealing-bond-dictionary')
        return self.task

    async def _run(self):
        try:
            recovered = await _finish_io(lambda: load_pending_ids(self.store, limit=self.max_pending))
            for uni in recovered:
                self.enqueue(uni)
        except Exception:
            self.failures += 1  # New incoming real quotes still enter this same queue.
        while not self._closed:
            await self.run_once()
            if self.pending:
                await asyncio.sleep(self.interval)
            else:
                self._event.clear()
                if not self.pending and not self._closed:
                    await self._event.wait()

    async def close(self):
        if not self._closed:
            self._closed = True
            self._event.set()
            if self.task is not None:
                self.task.cancel()
        if self.task is not None:
            with suppress(asyncio.CancelledError):
                await self.task
        # run_once 也可由调用方单独启动；等在途事务结束后，调用方才能关闭 store.conn。
        while self._lock.locked():
            with suppress(asyncio.CancelledError):
                async with self._lock:
                    return

"""2026-11-30 review fixes: QB live session, quote store, FIX framing and bond dictionary."""
import asyncio
import struct
import threading
import time

import pytest

from collector import managed_session as managed, qb_ws, store as quote_store
from collector.qtrade_fix import FixProtocolError, Framer, Session
from qt_fix_mock import header, quote, wire


def integer(n, v): return qb_ws._varint(n << 3) + qb_ws._varint(v)
def double(n, v): return qb_ws._varint((n << 3) | 1) + struct.pack('<d', v)
def data(n, value): return qb_ws._varint((n << 3) | 2) + qb_ws._varint(len(value)) + value


def quote_packet(key):
    body = (data(2, key.encode()) + integer(4, 100) + integer(5, 2) + integer(59, 1) + integer(16, 3)
            + double(14, 2.5) + integer(56, int(time.time() * 1000)))
    return qb_ws.encode_packet(qb_ws.PT_EVENT, qb_ws.EV_GROUP_MESSAGE_NOTIFICATION,
                               data(3, b'1_2') + integer(4, 1) + data(5, body))


class Cursor:
    def __init__(self, db): self.db = db
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def executemany(self, sql, rows):
        self.db.batches.append(len(rows))
        if self.db.fail:
            raise self.db.fail.pop(0)
        return len(rows)


class DB:
    def __init__(self, fail=()):
        self.batches, self.pings, self.fail, self.closed = [], 0, list(fail), False
    def cursor(self): return Cursor(self)
    def ping(self, **kw): self.pings += 1
    def begin(self): pass
    def commit(self): pass
    def rollback(self): pass
    def close(self): self.closed = True


class Wire:
    def __init__(self, frames, *, then_silent=True):
        self.frames, self.sent, self.then_silent = list(frames), [], then_silent
    async def __aenter__(self): return self
    async def __aexit__(self, *args): pass
    async def send(self, blob): self.sent.append(blob)
    async def recv(self):
        if self.frames:
            return self.frames.pop(0)
        await asyncio.Event().wait()


@pytest.fixture
def session(monkeypatch):
    import pymysql
    from collector import market_snapshot
    db = DB()
    monkeypatch.setattr(pymysql, 'connect', lambda **kw: db)
    monkeypatch.setattr(market_snapshot, 'fetch_snapshot', lambda *a: [])
    monkeypatch.setattr(managed, 'authenticate', lambda *a: {'t': 'synthetic-token', 'ea': int((time.time() + 600) * 1000)})
    return db


VALUES = {'cookie': 'sid=synthetic', 'sid': '', 'device_id': 'synthetic-device'}


# Item 4: a silent stream is detected and handed to the outer reconnect loop.

def test_silent_stream_after_missing_pongs_raises_connection_error(session, monkeypatch):
    monkeypatch.setattr(qb_ws, 'HEARTBEAT_SECONDS', 0.05)
    wire_ = Wire([])
    monkeypatch.setattr(managed, 'market_connect', lambda *a: wire_)
    async def run():
        return await asyncio.wait_for(managed.collect(VALUES, lambda **kw: None, {}), 3)
    with pytest.raises(ConnectionError) as error:
        asyncio.run(run())
    assert error.value.code == 'QUOTE_STREAM_STALLED'
    assert any(qb_ws.decode_packet(blob)['type'] == qb_ws.PT_PING for blob in wire_.sent)


def test_pong_frames_keep_a_quiet_stream_alive(session, monkeypatch):
    monkeypatch.setattr(qb_ws, 'HEARTBEAT_SECONDS', 0.05)
    class Ponging(Wire):
        async def recv(self):
            await asyncio.sleep(0.03)
            return qb_ws.encode_packet(qb_ws.PT_PONG)
    monkeypatch.setattr(managed, 'market_connect', lambda *a: Ponging([]))
    async def run():
        task = asyncio.create_task(managed.collect(VALUES, lambda **kw: None, {}))
        await asyncio.sleep(0.5)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(run())


def test_frame_size_is_bounded():
    assert qb_ws.ws_connect_options('c', 't', 5)['max_size'] == qb_ws.MAX_FRAME_BYTES == 8 * 1024 * 1024
    assert not hasattr(qb_ws, 'maybe_inflate')


# Item 5: rows are written in bounded batches and flushed at shutdown.

def test_frames_are_batched_into_one_transaction_and_flushed_on_stop(session, monkeypatch):
    frames = [quote_packet('2_%d' % n) for n in range(30)]
    monkeypatch.setattr(managed, 'market_connect', lambda *a: Wire(frames))
    monkeypatch.setattr(managed, 'FLUSH_SECONDS', 30)
    updates = []
    async def run():
        task = asyncio.create_task(managed.collect(VALUES, lambda **kw: updates.append(kw), {}))
        for _ in range(100):
            if updates and updates[-1].get('quotes_received') == 30:
                break
            await asyncio.sleep(0.01)
        assert session.batches == []
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(run())
    assert session.batches == [30] and session.closed


def test_batch_limit_flushes_without_waiting(session, monkeypatch):
    monkeypatch.setattr(managed, 'market_connect', lambda *a: Wire([quote_packet('2_%d' % n) for n in range(5)]))
    monkeypatch.setattr(managed, 'FLUSH_ROWS', 2)
    monkeypatch.setattr(managed, 'FLUSH_SECONDS', 30)
    updates = []
    async def run():
        task = asyncio.create_task(managed.collect(VALUES, lambda **kw: updates.append(kw), {}))
        for _ in range(100):
            if any(u.get('quotes_written') == 4 for u in updates):
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(run())
    assert session.batches == [2, 2, 1]


def test_store_pings_only_after_a_failure_and_retries_lost_connection_once():
    import pymysql
    db = DB(fail=[pymysql.err.OperationalError(2006, 'gone away')])
    store = quote_store.Store(False)
    store.conn = db
    rows = [{'quote_key': 'k', 'seq_ns': 1}]
    assert store.save(quote_store.BEST_QUOTES, rows) == 1
    assert db.batches == [1, 1] and db.pings == 1
    assert store.save(quote_store.BEST_QUOTES, rows) == 1 and db.pings == 1
    db.fail = [RuntimeError('synthetic write failure')]
    with pytest.raises(RuntimeError):
        store.save(quote_store.BEST_QUOTES, rows)
    assert store.save(quote_store.BEST_QUOTES, rows) == 1 and db.pings == 2


# Item 19: no silent test-schema default and the new indexes are declared idempotently.

def test_database_requires_explicit_configuration(monkeypatch):
    monkeypatch.delenv('QB_MYSQL_DB', raising=False)
    monkeypatch.delenv('QB_MYSQL_PASSWORD', raising=False)
    with pytest.raises(RuntimeError, match='QB_MYSQL_DB'):
        quote_store.database_options()
    monkeypatch.setenv('QB_MYSQL_DB', 'synthetic_quotes')
    monkeypatch.setenv('QB_MYSQL_PASSWORD', '')
    assert quote_store.database_options()['database'] == 'synthetic_quotes'


def test_quote_indexes_are_declared_and_migration_is_conditional():
    from pathlib import Path
    from deploy.database_upgrade import quote_statements
    root = Path(quote_store.__file__).parent
    ddl = (root / 'schema_qb_live.sql').read_text()
    assert 'KEY idx_bond_cnbd_time (bond_uni_code, cnbd_date, update_time)' in ddl
    assert 'KEY idx_update_time (update_time)' in ddl
    assert len(quote_statements()) == 5
    migration = (root / 'migrate_qb_live_indexes.sql').read_text()
    assert migration.count('information_schema.statistics') == 2 and migration.count('ADD KEY') == 2


# Item 6: FIX 4.4 repeating groups are lists; duplicate top-level tags still fail.

def test_standard_repeating_group_is_parsed_without_overwriting_business_fields():
    fields = header('S', 2) + list(quote().items()) + [('453', '2'), ('448', 'party-a'), ('452', '1'),
                                                        ('448', 'party-b'), ('447', 'D'), ('452', '3')]
    decoded = Framer().feed(wire(fields))[0]
    assert decoded['453'] == [{'448': 'party-a', '452': '1'}, {'448': 'party-b', '447': 'D', '452': '3'}]
    assert decoded['55'] == '合成债券' and '448' not in decoded


def test_nested_group_and_empty_group():
    fields = header('S', 2) + [('453', '1'), ('448', 'p'), ('802', '2'), ('523', 's1'), ('523', 's2'), ('735', '0'), ('55', 'x')]
    decoded = Framer().feed(wire(fields))[0]
    assert decoded['453'] == [{'448': 'p', '802': [{'523': 's1'}, {'523': 's2'}]}]
    assert decoded['735'] == [] and decoded['55'] == 'x'


@pytest.mark.parametrize('fields', [
    [('55', 'a'), ('55', 'b')],
    [('453', '2'), ('448', 'only-one')],
    [('453', '1'), ('448', 'a'), ('448', 'b')],
    [('453', '1'), ('452', '1'), ('448', 'a')],
    [('453', '1'), ('448', 'a'), ('452', '1'), ('452', '2')],
    [('453', 'x')],
])
def test_non_group_duplicates_and_invalid_groups_are_rejected(fields):
    with pytest.raises(FixProtocolError):
        Framer().feed(wire(header('S', 2) + fields))


# Item 17: plaintext FIX requires only the explicit plaintext confirmation (vendor leased-line TCP).

def tls(host, confirmed=True):
    return Session({'transport': 'tcp', 'plaintext_confirmed': confirmed, 'host': host, 'heartbeat_seconds': 30},
                   receive=lambda _: None, update=lambda **_: None).tls_context()


def test_plaintext_requires_confirmation_and_then_allows_leased_line_hosts():
    for host in ('203.0.113.5', '127.0.0.1'):
        with pytest.raises(FixProtocolError, match='QT_PLAINTEXT_NOT_CONFIRMED'):
            tls(host, confirmed=False)
    assert tls('203.0.113.5') is None and tls('10.8.0.2') is None and tls('127.0.0.1') is None


# Item 20: a bond the dictionary keeps answering without is retried hourly.

def test_permanently_missing_bond_backs_off_to_hourly():
    from collector import bond_dictionary as module
    class Resolver:
        def resolve(self, ids): return []
    class Store:
        _lock = threading.RLock()
        class conn:
            @staticmethod
            def ping(**kw): pass
            @staticmethod
            def cursor():
                class C:
                    def __enter__(self): return self
                    def __exit__(self, *a): return False
                    def execute(self, *a): pass
                    def fetchall(self): return []
                return C()
    worker = module.DictionaryWorker(Resolver(), Store(), retry_seconds=0)
    worker.enqueue(1001)
    for attempt in range(module.MISSING_FAST_ATTEMPTS):
        worker._due.clear()
        asyncio.run(worker.run_once())
        delay = worker._due[1001] - time.monotonic()
        assert (delay > 3000) == (attempt + 1 >= module.MISSING_FAST_ATTEMPTS)


def test_dictionary_failures_do_not_count_as_missing():
    from collector import bond_dictionary as module
    class Resolver:
        def resolve(self, ids): raise module.DictionaryError('SYNTHETIC_HTTP_FAILURE')
    class Store:
        _lock = threading.RLock()
        conn = None
    worker = module.DictionaryWorker(Resolver(), Store(), retry_seconds=0)
    worker.enqueue(1001)
    for _ in range(module.MISSING_FAST_ATTEMPTS + 2):
        worker._due.clear()
        asyncio.run(worker.run_once())
    assert worker._due[1001] - time.monotonic() < 61


def test_dictionary_reexports_only_used_sources():
    from collector import bond_dictionary as module
    assert not hasattr(module, '_CAMEL') and not hasattr(module, 'identifier')
    assert not (__import__('pathlib').Path(module.__file__).parent / 'qb_run.py').exists()

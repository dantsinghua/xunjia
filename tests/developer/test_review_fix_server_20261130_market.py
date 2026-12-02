"""2026-11-30 review fixes: cache snapshots, detail locking, poll recovery, exact best-price sums."""
from tests.market_source_support import qt_book
import asyncio
import datetime as dt
from decimal import Decimal
import threading
import time
from types import SimpleNamespace

import pytest

from server import market_cache as db
from server import qb_source
from server.qb_source import QBSource, ReplayQBSource
from server.market import parse_filter
from server.quote_runtime import QBMarket


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(db, '_conn', None)
    rows = [dict(bond_uni_code=str(i), windcode=f'{i:06}.IB', sec_name='券' + str(i)) for i in range(1, 4)]
    connection = db.init_db(rows, path=str(tmp_path / 'quotes.db'))
    db.upsert_quotes([dict(bond_uni_code=str(i), group_name='bond-all', issue_time=i, best_bid=2.0, clearing='+1')
                      for i in range(1, 4)])
    yield connection
    connection.close()


def test_page_reads_do_not_wait_for_the_writer_lock(cache):
    held, release = threading.Event(), threading.Event()

    def writer():
        with db.transaction():
            held.set()
            release.wait(5)
    thread = threading.Thread(target=writer)
    thread.start()
    try:
        assert held.wait(5)
        result = {}
        reader = threading.Thread(target=lambda: result.update(page=db.query_public(parse_filter({}), {}, limit=10)))
        reader.start()
        reader.join(2)
        assert not reader.is_alive(), 'public page blocked behind an open market write'
        assert result['page'][1] == 3
        assert len(db.static_by_codes(['1', '2'])) == 2
    finally:
        release.set()
        thread.join(5)


def test_count_and_page_share_one_snapshot_while_writes_commit(cache):
    with db.snapshot():
        first = db.query_public(parse_filter({}), {}, limit=10)[1]
        db.upsert_quotes([dict(bond_uni_code='9', group_name='bond-all', issue_time=9, best_bid=2.0)])
        with db.transaction() as c:
            c.execute("INSERT INTO bond_static(bond_uni_code,windcode,sec_name) VALUES('9','000009.IB','券9')")
        assert db.query_public(parse_filter({}), {}, limit=10)[1] == first
    assert db.query_public(parse_filter({}), {}, limit=10)[1] == first + 1


def book_row(**values):
    return dict(broker_id=2, bid_quote_type=3, bid_vol=100, ofr_yield=None, ofr_quote_type=0, ofr_vol=None,
                bid_pending=0, ofr_pending=0, bid_vol_str='+1', ofr_vol_str=None,
                update_time=dt.datetime(2026, 10, 13), bid_yield=2.1, **values)


def test_detail_history_runs_outside_book_lock_on_its_own_connection(monkeypatch):
    src = QBSource()
    src.book = {100: {2: book_row()}}
    entered, release = threading.Event(), threading.Event()
    connections = []

    class Feed:
        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, params):
            entered.set()
            assert release.wait(5)

        def fetchall(self):
            return []

    def connect(**_):
        connections.append(Feed())
        return connections[-1]
    monkeypatch.setattr(qb_source.pymysql, 'connect', connect)
    worker = threading.Thread(target=src.detail, args=('100',))
    worker.start()
    try:
        assert entered.wait(5)
        assert src._lock.acquire(timeout=1), 'poll/valuation must not wait for detail history SQL'
        src._lock.release()
        assert src.conn is None and src._detail_conn is connections[0]
    finally:
        release.set()
        worker.join(5)


def test_detail_history_is_briefly_cached_per_bond(monkeypatch):
    src = QBSource()
    src.book = {100: {2: book_row()}}
    statements = []

    class Feed:
        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, params):
            statements.append(sql)

        def fetchall(self):
            return []
    monkeypatch.setattr(src, '_c', lambda: Feed())
    for _ in range(5):
        assert src.detail('100')['quotes']
    assert len(statements) == 4


def test_valuation_history_query_avoids_window_function(monkeypatch):
    src = QBSource()
    src.book = {100: {2: book_row()}}
    statements = []

    class Feed:
        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, sql, params):
            statements.append(sql)

        def fetchall(self):
            return []
    monkeypatch.setattr(src, '_c', lambda: Feed())
    src.detail('100')
    valuation = next(sql for sql in statements if 'cnbd_yield_mat FROM' in sql or 'q.cnbd_yield_mat' in sql)
    assert 'ROW_NUMBER' not in valuation and 'GROUP BY cnbd_date' in valuation


def test_failed_poll_closes_connection_instead_of_restoring_it(tmp_path, monkeypatch):
    monkeypatch.setattr(db, '_conn', None)
    db.init_db(path=str(tmp_path / 'poll.db'))
    src = QBSource()
    closed = []

    class Connection:
        def ping(self, **_):
            pass

        def close(self):
            closed.append(True)

        def cursor(self):
            raise OSError('synthetic lost session')
    src.conn = Connection()
    with pytest.raises(OSError):
        src.poll()
    assert closed == [True] and src.conn is None


def test_market_loop_backs_off_after_repeated_failures(monkeypatch):
    from server.app import market_loop
    sleeps, polls = [], []
    original = asyncio.sleep

    class Source:
        def poll(self):
            polls.append(1)
            if len(polls) == 8:
                return []
            raise OSError('synthetic source down')

    async def record(delay):
        sleeps.append(delay)
        if len(sleeps) >= 9:
            raise asyncio.CancelledError()
        await original(0)
    monkeypatch.setattr(asyncio, 'sleep', record)
    quote = SimpleNamespace(reader_result=lambda **k: None)
    service = SimpleNamespace(diagnostics=SimpleNamespace(record=lambda *a, **k: None))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(market_loop(Source(), None, quote, service, {}))
    assert sleeps == [1, 2, 4, 8, 16, 30, 30, .5, 1]


def test_same_price_detection_and_size_sum_are_exact():
    src = QBSource()
    src.brokers = {1: 'A', 2: 'B', 3: 'C'}
    # 1.00005 is strictly better than 1.0001; float rounding used to merge them as one price.
    best = src._best_side([dict(broker_id=1, bid_yield=Decimal('1.00005'), bid_vol=100),
                           dict(broker_id=2, bid_yield=Decimal('1.0001'), bid_vol=200)], 'bid_yield', 'bid_vol', pick_max=False)
    assert (best['yield'], best['vol'], best['side']) == (1.0, 100, 'A') and isinstance(best['yield'], float)
    # 0.1+0.2+0.2 is exactly 0.5 (half-even 0), not the float 0.5000000000000001.
    summed = src._best_side([dict(broker_id=1, bid_yield=2.1, bid_vol=Decimal('0.1')),
                             dict(broker_id=2, bid_yield=Decimal('2.10'), bid_vol=Decimal('0.2')),
                             dict(broker_id=3, bid_yield='2.1000', bid_vol=Decimal('0.2'))], 'bid_yield', 'bid_vol', pick_max=False)
    assert summed['vol'] == 0 and set(summed['side'].split('/')) == {'A', 'B', 'C'}


def test_qb_market_poll_reads_static_rows_in_one_batch(cache, monkeypatch):
    market = QBMarket.__new__(QBMarket)
    market.db = db
    market.groups = {}
    market.source = SimpleNamespace(last_id=0, poll=lambda: [(i, {'bond_uni_code': str(i), 'issue_time': i, 'clearing': '+1'})
                                                             for i in range(1, 4)])
    calls = []
    original = db.static_by_codes
    monkeypatch.setattr(db, 'static_by_codes', lambda codes: calls.append(list(codes)) or original(codes))
    assert len(market.poll()) == 3
    assert calls == [['1', '2', '3']]


def test_replay_is_a_separate_source_without_live_checkpoint():
    assert not hasattr(QBSource, '_fetch_replay')
    assert QBSource.live is True and ReplayQBSource.live is False
    assert not hasattr(qb_source, 'INTENT') and not hasattr(qb_source, 'DIRTY')
    assert not hasattr(qb_source, 'MYSQL') and not hasattr(qb_source, 'DB_PATH')


def test_qa_tool_bounds_distinct_quote_history_lookups(tmp_path):
    from server.qa_workflow import QAWorkflow, MAX_DETAIL_LOOKUPS
    looked = []
    rows = [{'code': f'{i:06}.IB', 'name': 'x', 'issueTime': i} for i in range(20)]
    market = SimpleNamespace(page=lambda owner, filter_spec, limit: {'data': rows, 'hasMore': False},
                             detail_provider=lambda code: looked.append(code) or {'quotes': []}, qt_provider=qt_book(None))
    flow = QAWorkflow(market, config_path=tmp_path / 'config' / 'qa.json')
    groups = flow._market_groups('alice', ['q%d' % i for i in range(5)], 'best', time.time())
    assert len(set(looked)) <= MAX_DETAIL_LOOKUPS == 40
    assert all(len(group['candidates']) == 20 for group in groups)
    many = [{'code': f'{i:06}.IB', 'name': 'x', 'issueTime': i} for i in range(100)]
    market.page = lambda owner, filter_spec, limit: {'data': many[int(filter_spec['keyword'][1:]) * 20:][:20], 'hasMore': False}
    looked.clear()
    groups = flow._market_groups('alice', ['q%d' % i for i in range(5)], 'best', time.time())
    assert len(looked) == 40 and groups[2]['truncated'] and len(groups[2]['candidates']) == 0

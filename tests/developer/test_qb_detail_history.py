import datetime as dt
import sqlite3
from zoneinfo import ZoneInfo

import pytest

from server.market import MarketService
from server.qb_source import QBSource


@pytest.fixture
def history(monkeypatch):
    zone = ZoneInfo('Asia/Shanghai')
    now = dt.datetime(2026, 8, 31, 0, 20, tzinfo=zone)
    monkeypatch.setattr('server.qb_source.time.time', now.timestamp)
    raw = sqlite3.connect(':memory:')
    raw.executescript("""
        CREATE TABLE qb_live_trade(id INTEGER PRIMARY KEY,bond_uni_code INTEGER,trade_time TEXT,
            broker_id INTEGER,deal_type INTEGER,trade_yield REAL,capture_time TEXT);
        CREATE TABLE qb_live_best_quote(id INTEGER PRIMARY KEY,bond_uni_code INTEGER,update_time TEXT,
            bid_yield REAL,ofr_yield REAL,cnbd_yield_mat REAL,bid_quote_type INTEGER,ofr_quote_type INTEGER,
            bid_vol_str TEXT,ofr_vol_str TEXT,cnbd_date TEXT);
        CREATE INDEX idx_bond_time ON qb_live_trade(bond_uni_code, trade_time);
        CREATE INDEX idx_quote_time ON qb_live_best_quote(bond_uni_code, update_time);
    """)
    class Cursor:
        def __enter__(self):
            self.cursor = raw.cursor()
            return self

        def __exit__(self, *args):
            self.cursor.close()

        def execute(self, query, params):
            values = [v.isoformat(' ') if isinstance(v, dt.datetime)
                      else v.isoformat() if isinstance(v, dt.date) else v for v in params]
            self.cursor.execute(query.replace('%s', '?'), values)

        def fetchall(self):
            rows = self.cursor.fetchall()
            if self.cursor.description[0][0] in ('trade_time', 'update_time'):
                return [(dt.datetime.fromisoformat(stamp), *values) for stamp, *values in rows]
            return rows

    src = QBSource()
    src.dict = {1: ('B.IB', '合成券')}
    src.code2uni = {'B.IB': 1}
    src.book = {1: {}}
    monkeypatch.setattr(src, '_c', lambda: type('Connection', (), {'cursor': Cursor})())
    def trade(i, when, rate, captured=None, uni=1):
        raw.execute('INSERT INTO qb_live_trade VALUES(?,?,?,?,?,?,?)',
                    (i, uni, when, 1, 0, rate, captured or when))

    def valuation(i, observed, day, rate, uni=1):
        raw.execute('INSERT INTO qb_live_best_quote(id,bond_uni_code,update_time,cnbd_date,cnbd_yield_mat) VALUES(?,?,?,?,?)',
                    (i, uni, observed, day, rate))
    yield src, trade, valuation, now
    raw.close()


def test_calendar_trade_mean_as_of_and_valuation_provenance(history):
    src, trade, valuation, now = history
    trade(1, '2026-02-28 23:59', 9)
    trade(2, '2026-03-01 00:00', 1.7)
    trade(3, '2026-08-30 11:00', 1.56)
    trade(4, '2026-08-30 14:00', 1.60, captured='2026-08-31 00:01')
    trade(5, '2026-08-31 00:21', 8)
    trade(6, '2026-08-30 12:00', 8, uni=2)
    valuation(1, '2026-08-29 10:00', '2026-08-28', 1.5)
    valuation(2, '2026-08-30 10:00', '2026-08-28', 1.6)
    valuation(3, '2026-08-30 10:00', '2026-08-28', 1.61)
    valuation(4, '2026-08-30 11:00', None, 9)
    valuation(5, '2026-08-31 00:21', '2026-08-28', 8)
    detail = src.detail('B.IB')
    assert detail['trades'] == []
    assert detail['trades_total_today'] == 0
    assert detail['hist']['as_of'] == now.timestamp()
    stamp = lambda day: dt.datetime.fromisoformat(day+'T00:00:00+08:00').timestamp()
    assert detail['hist']['avg_trade'] == [
        {'t': stamp('2026-03-01'), 'y': 1.7}, {'t': stamp('2026-08-30'), 'y': 1.58}]
    assert detail['hist']['cnbd_val'] == [{'t': stamp('2026-08-28'), 'y': 1.61}]


def test_today_count_independent_of_limit_through_market_detail(history):
    src, trade, _, _ = history
    for i in range(55):
        trade(i, '2026-08-31 00:10', 1.6)
    trade(55, '2026-08-31 00:00', None)
    repo = type('Repo', (), {})()
    market = MarketService(repo, detail_provider=src.detail)
    market.resolve = lambda owner, query: [{'code': 'B.IB'}]
    detail = market.detail('alice', 'B.IB')
    assert detail['trades_total_today'] == 56
    assert len(detail['trades']) == 50
    assert detail['hist']['avg_trade'][0]['y'] == 1.6
    assert detail['hist']['cnbd_val'] == []


def test_off_book_history_requires_real_dictionary_identity_and_owner_visibility(history):
    from unittest.mock import Mock

    src, trade, _, _ = history
    src.book.clear()
    trade(1, '2026-08-30 10:10', 1.58)
    detail = src.detail('B.IB')
    assert detail['quotes'] == []
    assert detail['hist']['avg_trade'][0]['y'] == 1.58
    assert src.detail('UNI1') == detail

    guarded_source = Mock(wraps=src.detail)
    market = MarketService(object(), detail_provider=guarded_source)
    market.resolve = lambda owner, query: [{'code': 'B.IB'}] if owner == 'alice' else []
    assert market.detail('bob', 'B.IB') is None
    guarded_source.assert_not_called()
    assert market.detail('alice', 'B.IB')['hist'] == detail['hist']

    src.book[2] = {}
    assert src.detail('UNI2')['quotes'] == []
    del src.book[2]
    src._c = Mock(side_effect=AssertionError('Unknown dictionary identity must not query history'))
    src.dict[2] = ('UNI2', '未入字典')
    for key in ('missing', '999', 'UNI2'):
        assert src.detail(key) is None
    src._c.assert_not_called()

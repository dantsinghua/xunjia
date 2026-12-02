"""Public settlement and private QT preservation, isolated synthetic books."""
from tests.market_source_support import public_book
from copy import deepcopy
from datetime import datetime
import json
import sqlite3
from types import SimpleNamespace

import pytest

from server.qb_source import QBSource
from server.qt_quotes import QtQuoteBook
from tests.developer.test_qt_quote_views_20261028 import NOW, record, service


def quote(broker, bid_clear, ofr_clear, *, bid=2.0, ofr=2.2, volume=100):
    return dict(broker_id=broker, bid_yield=bid, bid_vol=volume,
        bid_pending=0, bid_vol_str=bid_clear, ofr_yield=ofr, ofr_vol=volume,
        ofr_pending=0, ofr_vol_str=ofr_clear, update_time=datetime(2026, 11, 6, 10))


def source():
    item = QBSource()
    item.brokers = {2: 'Synthetic-A', 9: 'Synthetic-B'}
    return item


def test_mixed_bid_offer_settlements_cannot_be_presented_as_one_comparable_row():
    row = source()._best_of([quote(2, '+0', '+1')])
    assert not (row['best_bid'] is not None and row['best_ofr'] is not None), row
    if row['best_bid'] is not None:
        assert row['clearing'] == '+0'
    if row['best_ofr'] is not None:
        assert row['clearing'] == '+1'


def test_same_price_volumes_from_different_settlements_are_never_summed():
    row = source()._best_of([quote(2, '+0', '+0', ofr=None, volume=100),
                             quote(9, '+1', '+1', ofr=None, volume=200)])
    assert row['best_bid_vol'] in (100, 200), row
    assert (row['best_bid_vol'], row['clearing']) in ((100, '+0'), (200, '+1'))
    assert '/' not in row['best_bid_side']


@pytest.mark.parametrize('raw,expected', [('', None), ('数量待定', None), ('+N', '+N')])
def test_unknown_and_variable_settlement_are_not_rewritten_to_plus_one(raw, expected):
    row = source()._best_of([quote(2, raw, raw)])
    assert row['clearing'] == expected, row


def test_priceless_public_placeholder_cannot_hide_valid_qt_or_private_intent(tmp_path):
    book = QtQuoteBook(tmp_path / 'qt.db', source_id='review',
                      account_owners={'qt-alice': 'alice'}, clock=lambda: NOW)
    book.ingest(record(BidSettlType='1', OfrSettlType='1'), event_id='review', sequence=1)
    placeholder = dict(code='000001.IB', name='Synthetic', bondUniCode='123', flowId=1,
        clearing='+1', ob=None, obv=None, obs=None, oo=None, oov=None, oos=None)
    before = deepcopy(placeholder)
    market = service(book, broker=[placeholder])
    floors = {'000001.IB': {'instructions': [
        {'our_side': 'BUY', 'target_volume': '11', 'boundary': {'kind': 'YIELD', 'value': '1.7'}},
        {'our_side': 'SELL', 'target_volume': '22', 'boundary': {'kind': 'YIELD', 'value': '2.9'}},
    ]}}
    market.repo.market_overlays = lambda owner: ({}, floors if owner == 'alice' else {})
    rows = market.page('alice')['data']
    assert len(rows) == 1, 'An unpriced +1 placeholder must not hide valid +0 QT prices'
    row = rows[0]
    assert (row['clearing'], row['ob'], row['oo']) == ('+0', '2.00', '2.20')
    assert tuple(row[key] for key in ('ib', 'ibv', 'io', 'iov')) == ('1.7', '11', '2.9', '22')
    filtered = market.page('alice', filter_spec={'chips': {'清算': 1}})['data'][0]
    assert tuple(filtered[key] for key in ('ib', 'ibv', 'io', 'iov')) == ('1.7', '11', '2.9', '22')
    assert placeholder == before
    assert market.page('other')['data'] == [], 'QT counterpart data stays owner scoped'


@pytest.fixture
def cached_market(tmp_path, monkeypatch):
    from server import market_cache
    from server.market import MarketService
    from server.quote_runtime import QBMarket
    monkeypatch.setattr(market_cache, '_conn', None)
    connection = market_cache.init_db([dict(bond_uni_code=str(i), windcode=f'{i:06}.IB',
        sec_name='Synthetic') for i in (1, 2, 3)], path=str(tmp_path / 'cache.db'))
    reader = QBMarket.__new__(QBMarket)
    reader.db, reader.source, reader.groups = market_cache, source(), {}
    instructions = {'instructions': [
        {'our_side': 'BUY', 'target_volume': '11', 'boundary': {'kind': 'YIELD', 'value': '1.7'}},
        {'our_side': 'SELL', 'target_volume': '22', 'boundary': {'kind': 'YIELD', 'value': '2.9'}},
    ]}
    repo = SimpleNamespace(market_overlays=lambda owner: ({}, {'000001.IB': instructions} if owner == 'alice' else {}))
    market = MarketService(repo, public_source=public_book(reader))
    try:
        yield market, reader, connection
    finally:
        connection.close()


def test_real_cache_filters_and_paginates_selected_settlement_before_limit(cached_market):
    market, reader, connection = cached_market
    for uni in (1, 2, 3):
        grouped = reader.source._best_of([quote(2, '+0', '+1', bid=2, ofr=2 + uni / 10)])
        reader.db.upsert_quotes([dict(bond_uni_code=str(uni), group_name='bond-clearing_T0', **grouped)])[0]
    filters = {'chips': {'清算': 2}, 'prices': {'Ofr': {'lo': '2.2'}}}
    first = market.page('alice', filter_spec=filters, limit=1)
    assert first['total'] == 2 and len(first['data']) == 1
    second = market.page('alice', filter_spec=filters, limit=1,
                         before=first['nextBefore'], before_uni=first['nextUni'])
    assert len(second['data']) == 1
    rows = first['data'] + second['data']
    assert {row['code'] for row in rows} == {'000002.IB', '000003.IB'}
    assert all(row['clearing'] == '+1' and row['ob'] is None for row in rows)
    assert {row['oo'] for row in rows} == {2.2, 2.3}
    assert connection.execute('SELECT COUNT(*) FROM quote_flow').fetchone()[0] == 3


def test_public_settlement_variants_cannot_override_or_leak_private_four_fields(cached_market):
    market, reader, _ = cached_market
    grouped = reader.source._best_of([quote(2, '+0', '+1')])
    variants = json.loads(grouped['settlement_quotes'])
    for values in variants.values():
        values.update(ib='OTHER_OWNER_SECRET', ibv=777, io='OTHER_OWNER_SECRET', iov=888,
                      owner='private-owner', instructions=[{'secret': 'private-instruction'}])
    grouped['settlement_quotes'] = json.dumps(variants)
    reader.db.upsert_quotes([dict(bond_uni_code='1', group_name='bond-clearing_T0', **grouped)])[0]
    for chip in (1, 2):
        own = market.page('alice', filter_spec={'chips': {'清算': chip}})['data'][0]
        other = market.page('bob', filter_spec={'chips': {'清算': chip}})['data'][0]
        assert tuple(own[key] for key in ('ib', 'ibv', 'io', 'iov')) == ('1.7', '11', '2.9', '22')
        assert tuple(other[key] for key in ('ib', 'ibv', 'io', 'iov')) == (None,) * 4
        assert not any(secret in json.dumps([own, other]) for secret in
                       ('OTHER_OWNER_SECRET', 'private-owner', 'private-instruction'))


def test_old_cache_additive_column_migration_keeps_history_and_original_flow_ids(tmp_path, monkeypatch):
    from server import market_cache
    monkeypatch.setattr(market_cache, '_conn', None)
    path = tmp_path / 'legacy.db'
    with sqlite3.connect(path) as connection:
        connection.executescript(market_cache._SCHEMA.replace(', settlement_quotes TEXT', ''))
        connection.executemany('INSERT INTO quote_flow(flow_id,bond_uni_code,group_name,issue_time,best_bid,clearing) '
            'VALUES(?,?,?,?,?,?)', [(7, '1', 'bond-clearing_T0', 10, 2.1, '+0'),
                                   (13, '1', 'bond-clearing_T1', 20, 2.2, '+1')])
    connection = market_cache.init_db(path=str(path))
    try:
        for _ in range(2):
            market_cache.init_db(path=str(path))
            rows = connection.execute('SELECT flow_id,best_bid,clearing,settlement_quotes FROM quote_flow ORDER BY flow_id').fetchall()
            assert [tuple(row) for row in rows] == [(7, 2.1, '+0', None), (13, 2.2, '+1', None)]
        fid = market_cache.upsert_quotes([dict(bond_uni_code='1', group_name='bond-clearing_T1',
                                             issue_time=30, best_bid=2.3, clearing='+1')])[0]
        assert fid > 13
    finally:
        connection.close()

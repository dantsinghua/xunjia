"""BIZ01: actual cache/QBMarket/QT adapters, isolated SQLite and synthetic quotes."""
from tests.market_source_support import public_book, qt_book
from types import SimpleNamespace

import pytest

from server import market_cache
from server.market import MarketService
from server.qt_quotes import QtQuoteBook
from server.quote_runtime import QBMarket
from tests.developer.test_qt_quote_views_20261028 import NOW, record, service as synthetic_service


@pytest.fixture
def market(tmp_path):
    market_cache.init_db([{'bond_uni_code': '123', 'windcode': '000001.IB',
                          'sec_name': 'Synthetic'}], path=str(tmp_path / 'public.db'))
    market_cache.upsert_quotes([{'bond_uni_code': '123', 'group_name': 'bond-all',
        'issue_time': int(NOW * 1000), 'best_bid': 2., 'best_bid_vol': 100,
        'best_bid_side': 'QB', 'best_ofr': 3., 'best_ofr_vol': 200,
        'best_ofr_side': 'QB', 'clearing': '+0'}])[0]
    public = object.__new__(QBMarket)  # Attach cache only; never create QBSource.
    public.db = market_cache
    book = QtQuoteBook(tmp_path / 'qt.db', source_id='synthetic',
                       account_owners={'qt-alice': 'alice'}, clock=lambda: NOW)
    service = MarketService(SimpleNamespace(market_overlays=lambda owner: ({}, {})),
                            public_source=public_book(public), qt_provider=qt_book(book))
    return service, book


def rows(service, chip, owner='alice', groups=None):
    filters = {'channel': 'best', 'chips': {'清算': chip}}
    if groups: filters['groups'] = groups
    return service.page(owner, filter_spec=filters)['data']


@pytest.mark.parametrize('chip,clearing,settlement', [(1, '+0', '1'), (2, '+1', '2')])
def test_target_settlement_compares_only_matching_public_and_private_prices(market, chip, clearing, settlement):
    service, book = market
    book.ingest(record(BidPx='2.5', OfferPx='2.7', BidSettlType=settlement,
                       OfrSettlType=settlement), event_id='e1', sequence=1)
    actual = rows(service, chip)
    assert len(actual) == 1
    row = actual[0]
    assert row['clearing'] == clearing
    if chip == 1:
        assert (row['ob'], row['obv'], row['obs']) == (2., 100, 'QB')
        assert (row['oo'], row['oov'], row['oos']) == (3., 200, 'QB')
    else:
        assert (row['ob'], row['obv'], row['obs']) == ('2.5', '1000', 'QT')
        assert (row['oo'], row['oov'], row['oos']) == ('2.7', '2000', 'QT')
        assert row['winning_bid']['settlement'] == clearing
        assert row['winning_ofr']['settlement'] == clearing


def test_absent_settlement_does_not_relabel_public_quote(market):
    service, book = market
    book.ingest(record(), event_id='e1', sequence=1)
    assert rows(service, 3) == [], 'No +N quote exists in either source'
    assert service.page('alice', filter_spec={'channel': 'broker'})['data'][0]['clearing'] == '+0'


def test_real_public_plus_n_is_preserved_without_borrowing_private_plus_one(market):
    service, book = market
    market_cache.upsert_quotes([{'bond_uni_code': '123', 'group_name': 'bond-all',
        'issue_time': int(NOW * 1000) + 1, 'best_bid': 2., 'best_bid_vol': 100,
        'best_bid_side': 'QB', 'best_ofr': 3., 'best_ofr_vol': 200,
        'best_ofr_side': 'QB', 'clearing': '+N'}])[0]
    book.ingest(record(BidPx='1.5', OfferPx='3.7'), event_id='e1', sequence=1)
    row = rows(service, 3)[0]
    assert (row['clearing'], row['ob'], row['obv'], row['obs']) == ('+N', 2., 100, 'QB')
    assert (row['oo'], row['oov'], row['oos']) == (3., 200, 'QB')
    assert rows(service, 2)[0]['winning_bid']['settlement'] == '+1'


@pytest.mark.parametrize('side', ['bid', 'ofr'])
def test_one_sided_private_quote_never_borrows_other_settlement_price_or_volume(market, side):
    service, book = market
    values = record(BidPx='2.5', OfferPx='2.7')
    for key in (('OfferPx', 'OfferSize') if side == 'bid' else ('BidPx', 'BidSize')):
        values.pop(key)
    book.ingest(values, event_id='e1', sequence=1)
    row = rows(service, 2)[0]
    price, volume, source = ('oo', 'oov', 'oos') if side == 'bid' else ('ob', 'obv', 'obs')
    assert (row.get(price), row.get(volume), row.get(source)) == (None, None, None)
    assert row['winning_' + side]['settlement'] == '+1'


def test_group_filter_and_owner_preserve_settlement_identity(market):
    service, book = market
    book.ingest(record(BidPx='2.5', OfferPx='2.7'), event_id='e1', sequence=1)
    row = rows(service, 2, groups=['bond-clearing_T1'])[0]
    assert (row['clearing'], row['ob'], row['oo']) == ('+1', '2.5', '2.7')
    assert rows(service, 2, owner='bob') == []
    assert rows(service, 1, owner='bob')[0]['ob'] == 2.


@pytest.mark.parametrize('public', [False,True])
def test_unknown_settlement_never_becomes_a_best_quote_even_without_public_prices(market,public):
    _,book=market
    fields=record()
    fields.pop('BidSettlType');fields.pop('OfrSettlType')
    book.ingest(fields,event_id='unknown',sequence=1)
    broker=[{'code':'000001.IB','name':'Synthetic','bondUniCode':'123','flowId':1,
             'ob':'1.0','obv':'10','obs':'QB','oo':'9.0','oov':'20','oos':'QB','clearing':None}] if public else []
    service=synthetic_service(book,broker=broker)
    assert service.page('alice')['data']==[]
    for chip in (1,2,3): assert rows(service,chip)==[]
    assert len(service.page('alice',filter_spec={'channel':'qt'})['data'])==1


@pytest.mark.parametrize('missing,price,volume,source,side,other',[
    ('BidSettlType','ob','obv','obs','bid','ofr'),
    ('OfrSettlType','oo','oov','oos','ofr','bid'),
])
def test_unknown_settlement_on_one_side_does_not_remove_other_confirmed_side(market,missing,price,volume,source,side,other):
    _,book=market
    fields=record();fields.pop(missing)
    book.ingest(fields,event_id='one-unknown',sequence=1)
    row=synthetic_service(book,broker=[]).page('alice')['data'][0]
    assert (row[price],row[volume],row[source])==(None,None,None)
    assert 'winning_'+side not in row
    assert row['winning_'+other]['settlement']=='+1'

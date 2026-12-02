"""Developer settlement regressions using only synthetic books and SQLite."""
from tests.market_source_support import public_book, qt_book
from datetime import datetime
from types import SimpleNamespace

import pytest

from server import market_cache as cache
from server.market import MarketService, parse_filter
from server.qb_source import QBSource
from server.quote_runtime import QBMarket


def raw(broker=2, *, bid=2., ofr=2.2, bid_clear='+0', ofr_clear='+1', volume=100):
    return dict(broker_id=broker, bid_yield=bid, ofr_yield=ofr,
                bid_vol=volume, ofr_vol=volume, bid_vol_str=bid_clear, ofr_vol_str=ofr_clear,
                bid_pending=0, ofr_pending=0, update_time=datetime(2026, 11, 6, 10))


@pytest.fixture
def market(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, '_conn', None)
    conn = cache.init_db([dict(bond_uni_code='1', windcode='000001.IB', sec_name='Synthetic')], path=str(tmp_path/'public.db'))
    src = QBSource(); src.brokers = {2:'A', 9:'B'}
    public = QBMarket.__new__(QBMarket); public.db = cache; public.source = src; public.groups = {}
    repo = SimpleNamespace(market_overlays=lambda owner: ({}, {'000001.IB':{'kind':'yield','value':'3.5'}} if owner=='alice' else {}))
    service = MarketService(repo, public_source=public_book(public))
    def feed(rows):
        best = src._best_of(rows)
        cache.upsert_quotes([dict(bond_uni_code='1', group_name=cache.clearing_group(best['clearing']), **best)])[0]
    yield service, src, conn, feed
    conn.close()


def test_single_clearing_projection_never_mixes_opposite_sides():
    row = QBSource()._best_of([raw()])
    assert not (row['best_bid'] is not None and row['best_ofr'] is not None)


def test_public_clearing_filters_select_original_other_side_before_limit_and_export(market):
    service, _, conn, feed = market
    feed([raw()])
    rows = service.page('alice', filter_spec={'chips':{'清算':2}})['data']
    assert len(rows)==1
    assert (rows[0]['clearing'], rows[0]['ob'], rows[0]['oo'], rows[0]['oov'], rows[0]['oos']) == ('+1', None, 2.2, 100, 'A')
    assert rows[0]['ib']==rows[0]['io']=='3.5'
    selected = parse_filter({'groups':['bond-clearing_T1'], 'prices':{'Ofr':{'lo':'2.1'}}})
    assert service.rows('alice', selected)[0]['oo']==2.2
    assert service.page('bob', filter_spec={'chips':{'清算':2}})['data'][0]['ib'] is None


def test_same_price_sums_only_the_selected_settlement_and_keeps_all_sources(market):
    service, _, _, feed = market
    feed([raw(2, ofr=None, volume=100), raw(9, ofr=None, bid_clear='+1', volume=200)])
    zero = service.page('alice', filter_spec={'chips':{'清算':1}})['data'][0]
    one = service.page('alice', filter_spec={'chips':{'清算':2}})['data'][0]
    assert (zero['ob'], zero['obv'], zero['obs'])==(2.,100,'A')
    assert (one['ob'], one['obv'], one['obs'])==(2.,200,'B')


@pytest.mark.parametrize('text, clearing', [('',None), ('quantity pending',None), ('+N','+N')])
def test_unknown_is_not_a_named_settlement(text, clearing):
    row = QBSource()._best_of([raw(bid_clear=text, ofr_clear=text)])
    assert row['clearing']==clearing
    if clearing is None:
        assert cache.clearing_group(clearing) != 'bond-clearing_TN'


def test_detail_retains_both_original_settlement_sides(monkeypatch):
    src=QBSource();src.book={1:{2:raw()}};src.brokers={2:'A'}
    class EmptyHistory:
        def cursor(self):return self
        def __enter__(self):return self
        def __exit__(self,*_):pass
        def execute(self,*_):pass
        def fetchall(self):return []
    monkeypatch.setattr(src,'_c',lambda:EmptyHistory())
    details=src.detail('1')['quotes']
    assert len(details)==2
    groups={r['clearing']:r for r in details}
    assert (groups['+0']['best_bid'],groups['+0']['best_bid_vol'],groups['+0']['best_bid_side'])==(2.,100,'A')
    assert groups['+0']['best_ofr'] is None
    assert (groups['+1']['best_ofr'],groups['+1']['best_ofr_vol'],groups['+1']['best_ofr_side'])==(2.2,100,'A')
    assert groups['+1']['best_bid'] is None


def test_legacy_group_query_uses_same_selected_settlement(market):
    _,_,_,feed=market;feed([raw()])
    from tests.market_cache_support import latest_by_groups
    rows,total=latest_by_groups(['bond-clearing_T1'])
    assert total==1
    assert rows[0]['latest']['best_ofr']==2.2 and rows[0]['latest']['best_bid'] is None


def test_qt_keeps_unpriced_bond_static_identity_and_valuation(market,tmp_path):
    from server.qt_quotes import QtQuoteBook
    from tests.developer.test_qt_quote_views_20261028 import NOW,record
    service,_,conn,_=market
    conn.execute('UPDATE bond_static SET val_yield=2.1 WHERE bond_uni_code=?',('1',))
    cache.upsert_quotes([dict(bond_uni_code='1',group_name='bond-clearing_T1',issue_time=1,clearing='+1')])[0]
    service.repo.market_overlays=lambda owner:({}, {})
    book=QtQuoteBook(tmp_path/'qt.db',source_id='dev',account_owners={'qt-alice':'alice'},clock=lambda:NOW)
    book.ingest(record(BidSettlType='1',OfrSettlType='1'),event_id='e',sequence=1)
    service.qt_provider=qt_book(book)
    row=service.page('alice')['data'][0]
    assert row['bondUniCode']=='1'
    assert row['val_yield']==2.1
    assert (row['clearing'],row['ob'],row['oo'])==('+0','2.00','2.20')


def test_selected_settlement_keyset_and_numeric_filters_keep_one_bond_per_row(market):
    service,src,conn,feed=market
    for i in range(1,8):
        if i>1:conn.execute('INSERT INTO bond_static(bond_uni_code,windcode,sec_name) VALUES(?,?,?)',(str(i),f'{i:06}.IB','Synthetic'))
        best=src._best_of([raw(ofr=2+i/10)])
        cache.upsert_quotes([dict(bond_uni_code=str(i),group_name='bond-clearing_T0',**best)])[0]
    conn.execute('UPDATE quote_latest SET flow_id=42')
    f={'chips':{'清算':2},'prices':{'Ofr':{'lo':'2.3'}}}
    before=0;uni=0;seen=[]
    for _ in range(5):
        data=service.page('alice',filter_spec=f,before=before,before_uni=uni,limit=2)
        assert data['total']==5
        seen.extend(r['code'] for r in data['data'])
        assert all(r['ob'] is None and r['clearing']=='+1' for r in data['data'])
        if not data['hasMore']:break
        before,uni=data['nextBefore'],data['nextUni']
    assert len(seen)==len(set(seen))==5


def test_legacy_cache_adds_only_variant_column_and_repeated_initialization_preserves_history(tmp_path,monkeypatch):
    import sqlite3
    monkeypatch.setattr(cache,'_conn',None)
    path=str(tmp_path/'legacy.db')
    db=sqlite3.connect(path)
    db.executescript(cache._SCHEMA.replace(', settlement_quotes TEXT',''))
    db.execute("INSERT INTO quote_flow(bond_uni_code,group_name,issue_time,best_bid,clearing) VALUES('old','bond-clearing_T1',10,2.5,'+1')")
    db.commit();db.close()
    initialized=cache.init_db(path=path)
    try:
        assert initialized.execute('SELECT best_bid,clearing,settlement_quotes FROM quote_flow').fetchone()[:]==(2.5,'+1',None)
        cache.init_db(path=path)
        assert initialized.execute('SELECT COUNT(*) FROM quote_flow').fetchone()[0]==1
        assert [r['name'] for r in initialized.execute('PRAGMA table_info(quote_latest)')].count('settlement_quotes')==1
    finally:initialized.close()


def test_public_variants_strip_private_and_nested_extra_fields(market):
    import json
    service,src,conn,feed=market
    best=src._best_of([raw()]);variants=json.loads(best['settlement_quotes'])
    variants['+0'].update(ib='OTHER-OWNER-SECRET', owner='other', instructions=[{'secret':'hidden'}])
    best['settlement_quotes']=json.dumps(variants)
    cache.upsert_quotes([dict(bond_uni_code='1',group_name='bond-clearing_T0',**best)])[0]
    row=service.page('bob')['data'][0]
    assert row['ib'] is None
    assert 'OTHER-OWNER-SECRET' not in json.dumps(row) and 'hidden' not in json.dumps(row)


def test_alternate_settlement_update_is_in_public_subscription_groups(market,monkeypatch):
    from server.quote_runtime import QuoteHub
    service,src,conn,feed=market
    public=service.public_source
    best=src._best_of([raw()]);delta=dict(bond_uni_code='1',**best)
    monkeypatch.setattr(src,'poll',lambda:[(1,delta)])
    emitted=public.poll();assert len(emitted)==1
    wire,groups=emitted[0]
    assert {'bond-clearing_T0','bond-clearing_T1'}<=groups
    assert wire['bb']==2 and wire['bo'] is None and wire['cl']=='+0'
    assert 'settlement_quotes' not in wire and not any(k in wire for k in ('ib','ibv','io','iov'))
    hub=QuoteHub();state={'groups':{'bond-clearing_T1'},'pending':{},'overflow':False}
    hub.clients[object()]=state;hub.publish(wire,groups)
    assert state['pending']['bond-clearing_T1']['1']['f']==1


def test_legacy_mixed_checkpoint_reprojects_once_then_restart_dedupes(market,monkeypatch):
    import json
    from server import qb_source
    _,src,conn,_=market
    when=datetime.now();record={**raw(), 'id':1,'seq_ns':1,'bond_uni_code':1,'update_time':when}
    old=dict(best_bid=2.,best_bid_vol=100,best_bid_side='A',best_ofr=2.2,best_ofr_vol=100,
             best_ofr_side='A',firmness='实盘',clearing='+0',issue_time=int(when.timestamp()*1000))
    fid=cache.upsert_quotes([dict(bond_uni_code='1',group_name='bond-clearing_T0',**old)])[0]
    old_cols=[k for k in cache.DYN_COLS if k!='settlement_quotes']
    key=[old.get(k) for k in old_cols]+[old['issue_time'],None,None,None,None]
    state=dict(last_id=1,book_day=when.date().isoformat(),wall_day=when.date().isoformat(),
               book={'1':{'2':record}},static_done={'1':True},last_best={'1':key})
    conn.execute('INSERT INTO qb_source_checkpoint VALUES(1,?)',(json.dumps(state,default=lambda x:x.isoformat()),))
    def restart():
        item=QBSource();item.dict={1:('000001.IB','Synthetic')};item.brokers={2:'A'}
        monkeypatch.setattr(item,'_refresh_dict',lambda:None)
        monkeypatch.setattr(item,'_fetch',lambda:[])
        return item
    item=restart();changes=item.poll()
    assert len(changes)==1 and changes[0][1]['best_ofr'] is None
    assert item.poll()==[] and restart().poll()==[]
    historic=conn.execute('SELECT best_ofr,clearing FROM quote_flow WHERE flow_id=?',(fid,)).fetchone()
    assert tuple(historic)==(2.2,'+0')
    assert conn.execute('SELECT COUNT(*) FROM quote_flow').fetchone()[0]==2


def test_intraday_samples_keep_each_native_settlement(monkeypatch):
    src=QBSource();src.book={1:{2:raw()}};when=raw()['update_time']
    class History:
        def cursor(self):return self
        def __enter__(self):return self
        def __exit__(self,*_):pass
        def execute(self,sql,*_):self.sql=sql
        def fetchall(self):
            if self.sql.startswith('SELECT update_time, bid_yield, ofr_yield'):
                return [(when,2.,2.2,2.1,3,3,'+0','+1')]
            return []
    monkeypatch.setattr(src,'_c',lambda:History())
    intra=src.detail('1')['intra']
    assert intra['bid'][0]['clearing']=='+0' and intra['ofr'][0]['clearing']=='+1'
    assert intra['bid'][0]['y']==2 and intra['ofr'][0]['y']==2.2 and intra['val'][0]['y']==2.1

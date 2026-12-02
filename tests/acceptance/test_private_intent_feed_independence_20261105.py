"""Persisted owner intent through actual ASGI/QB SQLite; no collector or sending.

Feed empty/stopped/restored are synthetic input-boundary states. The quote reader
and business projection are real; no real Innodealing credentials are available.
"""
from tests.market_source_support import public_book
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from server.app import create_app
from server.auth import AuthConfig
from server.market import MarketService
from server.negotiation.application_store import ApplicationStore
from server.negotiation.prices import LimitPolicy
from server.quote_runtime import QBMarket
from server.quote_control import QuoteControl
from server import market_cache

CODE='000200.IB'
FLOOR_CODE='000201.IB'
NOW=1_800_000_000
EXPECTED={'a':('1.2345','111','3.4567','222'),'b':('4.1234','333','5.6789','444')}


@pytest.fixture
def intent_desk(tmp_path,monkeypatch):
    monkeypatch.setattr(market_cache,'_conn',None)
    # Shared quote connection changes are maintainer-only.
    monkeypatch.setenv('XUNJIA_DIFY_MAINTAINERS','a')
    url='sqlite:///'+str(tmp_path/'owner-intents.sqlite')
    repo=ApplicationStore(url,initialize=True,clock=lambda:NOW)
    provider=QBMarket(str(tmp_path/'public-quotes.sqlite'))
    static=[{'bond_uni_code':str(200+i),'windcode':code,'sec_name':name,'val_yield':2.5,'net_price':100,'tags':[]}
            for i,(code,name) in enumerate([(CODE,'本人双侧意向合成券'),(FLOOR_CODE,'本人通用底价合成券')])]
    market_cache.init_db(static,path=str(tmp_path/'public-quotes.sqlite'))
    for owner,values in EXPECTED.items():
        account='synthetic-account-'+owner
        repo.bind_account(owner,account,'synthetic-workbench')
        for side,price,volume in [('BUY',values[0],values[1]),('SELL',values[2],values[3])]:
            group=repo.create_group(owner,bond_code=CODE,our_side=side,target_volume=volume,
                trade_day='2027-01-15',policy=LimitPolicy('ABSOLUTE',price),send_allowed=False)
            repo.add_member(owner,group,account_uid=account,peer_uid='synthetic-peer-'+side)
        # Existing code->single value reference is not a four-sided instruction.
        repo.save_preferences(owner,{'floors':{CODE:{'kind':'yield','value':8.88,'revision':1},
            FLOOR_CODE:{'kind':'yield','value':2.22 if owner=='a' else 6.66,'revision':1}}})
    assert all(g['state']=='OPEN' and not g['archived'] and g['trade_day']=='2027-01-15'
               for owner in EXPECTED for g in repo.group_rows(owner))
    state={'stopped':False}
    def feed(bid=2.1,ofr=2.2):
        market_cache.upsert_quotes([{'bond_uni_code':str(200+i),'group_name':'bond-all','issue_time':NOW*1000,
            'best_bid':bid,'best_ofr':ofr,'best_bid_vol':9000,'best_ofr_vol':8000,
            'best_bid_side':'synthetic-public','best_ofr_side':'synthetic-public',
            'ib':99.1,'io':99.2,'ibv':99999,'iov':88888} for i in range(2)])
    def empty():
        with market_cache.transaction() as tx:tx.execute('DELETE FROM quote_latest')
    issued_at = NOW
    @contextmanager
    def login(owner):
        # New application and new repository instance force DB re-read after login.
        nonlocal issued_at
        issued_at += 1
        fresh=ApplicationStore(url,clock=lambda:NOW)
        market=MarketService(fresh,public_source=public_book(None if state['stopped'] else provider),
            static_provider=market_cache.static_all,detail_provider=lambda code:{'quotes':[],'trades':[],'hist':{},'intra':{}})
        app=create_app(database_url=url,enable_background=False,market=market,
            quote_control=QuoteControl(directory=tmp_path/"quote-config",runtime_directory=tmp_path/"quote-runtime",reader=provider),
            auth_config=AuthConfig(sso_secret='synthetic-sso',session_secret='synthetic-intent-session-secret-32',clock=lambda:issued_at, state_dir=str(tmp_path / "state")))
        with TestClient(app) as client:
            sign=hashlib.md5(f'{owner}|{owner}|{issued_at}|synthetic-sso'.encode()).hexdigest()
            auth=client.post('/api/auth/business-sso',json={'userName':owner,'nickName':owner,'ts':str(issued_at),'sign':sign})
            assert auth.status_code==200,auth.text
            client.headers['Authorization']='Bearer '+auth.json()['token']
            yield app,client
    def persisted():
        fresh=ApplicationStore(url,clock=lambda:NOW)
        return {owner:(fresh.preferences(owner),fresh.market_overlays(owner)) for owner in EXPECTED}
    feed()
    case=SimpleNamespace(repo=repo,url=url,provider=provider,state=state,feed=feed,empty=empty,login=login,persisted=persisted)
    try:yield case
    finally:
        with repo.db.transaction(write=False) as tx:
            assert tx.execute('SELECT COUNT(*) AS n FROM xj2_command').fetchone()['n']==0
        market_cache.conn().close()


def values(row):return tuple(str(row[key]) for key in ('ib','ibv','io','iov'))


def read_rows(client,endpoint):
    if endpoint=='list':
        response=client.get('/api/bonds');assert response.status_code==200,response.text
        return response.json()['data']
    if endpoint=='resolve':
        response=client.post('/api/bonds/resolve',json={'selection':{'windcodes':[CODE,FLOOR_CODE]}})
        assert response.status_code==200,response.text
        return response.json()['data']
    response=client.get('/api/bond/'+CODE);assert response.status_code==200,response.text
    assert response.json()['ok'] is True,response.text
    return [response.json()['data']['bond']]


def assert_own(rows,owner,*,external_absent=False):
    by_code={row['code']:row for row in rows}
    assert CODE in by_code,'Persisted own BUY/SELL intent must remain readable without a public quote row'
    assert values(by_code[CODE])==EXPECTED[owner]
    assert {item['our_side'] for item in by_code[CODE]['instructions']}=={'BUY','SELL'}
    if FLOOR_CODE in by_code:
        floor=by_code[FLOOR_CODE]
        assert str(floor['ib'])==str(floor['io'])==('2.22' if owner=='a' else '6.66')
        assert floor['ibv'] is None and floor['iov'] is None
    if external_absent:
        assert by_code[CODE]['ob'] is None and by_code[CODE]['oo'] is None
        assert by_code[CODE]['obv'] is None and by_code[CODE]['oov'] is None


def test_two_sided_intents_are_owner_persistent_and_public_prices_cannot_override_them(intent_desk):
    case=intent_desk;before=deepcopy(case.persisted())
    for bid,ofr in [(2.1,2.2),(7.01,7.02),(None,None),(1.01,1.02)]:
        case.feed(bid,ofr)
        for owner in EXPECTED:
            with case.login(owner) as (_,client):
                rows=read_rows(client,'list');assert_own(rows,owner)
                row=next(row for row in rows if row['code']==CODE)
                assert row['ob']==bid and row['oo']==ofr
    assert case.persisted()==before


def test_empty_and_stopped_feed_do_not_erase_persisted_private_db_values(intent_desk):
    case=intent_desk;before=deepcopy(case.persisted())
    case.empty();case.state['stopped']=True
    for owner in EXPECTED:
        with case.login(owner) as (app,client):
            # This storage control alone is deliberately not a UI/resolve proof.
            assert app.state.repository.market_overlays(owner)==before[owner][1]
            data=client.get('/api/im/inquiry/floor').json()['data']
            assert data['bound'] is True and len(data['items'])==2
    case.state['stopped']=False;case.feed(7.1,7.2)
    assert case.persisted()==before


@pytest.mark.parametrize('state',['empty','stopped','restored'])
@pytest.mark.parametrize('endpoint',['list','resolve','detail'])
def test_no_public_feed_still_resolves_each_logged_in_users_own_internal_values(intent_desk,state,endpoint):
    case=intent_desk;before=deepcopy(case.persisted());case.empty()
    case.state['stopped']=state=='stopped'
    if state=='restored':case.feed(7.1,7.2)
    for owner in EXPECTED:
        with case.login(owner) as (_,client):
            assert_own(read_rows(client,endpoint),owner,external_absent=state!='restored')
    assert case.persisted()==before


def test_bp_reference_without_valuation_keeps_kind_and_bp_never_borrows_external_price(intent_desk):
    case=intent_desk
    case.repo.save_preferences('a',{'floors':{FLOOR_CODE:{'kind':'bp','value':7,'revision':2}}})
    with market_cache.transaction() as tx:
        tx.execute('UPDATE bond_static SET val_yield=NULL WHERE windcode=?',(FLOOR_CODE,))
    for bid,ofr in [(8.1,8.2),(9.1,9.2)]:
        case.feed(bid,ofr)
        with case.login('a') as (_,client):
            floors=client.get('/api/im/inquiry/floor').json()['data']['items']
            assert next(x for x in floors if x['code']==FLOOR_CODE)=={'code':FLOOR_CODE,'kind':'bp','value':7,'revision':2}
            row=next(x for x in read_rows(client,'list') if x['code']==FLOOR_CODE)
            assert row['floor']['kind']=='bp' and row['floor']['value']==7
            assert row['ib'] is None and row['io'] is None
            assert row['ibv'] is None and row['iov'] is None
            assert row['val_yield'] is None


def test_actual_quote_stop_on_isolated_control_keeps_cached_and_private_values(intent_desk):
    case=intent_desk;before=deepcopy(case.persisted())
    with case.login('a') as (_,client):
        response=client.post('/api/im/quote/stop')
        assert response.status_code==200,response.text
        assert response.json()['data']['collector_state']=='stopped'
        assert_own(read_rows(client,'list'),'a')
    assert case.persisted()==before

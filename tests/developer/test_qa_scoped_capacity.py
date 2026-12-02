"""The market callback ranks all eligible bonds before issuing its persisted receipt."""
from datetime import datetime, timedelta
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.market import MarketService
from server.qa_quote_selection import ZONE
from server.qa_routes import qa_router
from server.qa_workflow import QAWorkflow, TOOL_PATH
from server.qb_source import QBSource
from server.qt_control import QtControl
from server.qt_quotes import QtQuoteBook


BONDS = 40_116
PAIRS = 165_721
NOW = datetime(2030, 11, 20, 15, tzinfo=ZONE)
TODAY_OPEN = NOW.replace(hour=0, minute=0)
BROKER_QUESTION = '国利的1–2Y中票只看ofr'


def code(index):
    # Two independent dictionary entries identify the same economic bond.
    alias = index - 1 if index == BONDS - 30 + 8 else index
    return str(700_000 + alias) + '.IB'


def raw(broker, *, ofr=None, at=NOW, days=500, clear='+0'):
    return {'broker_id': broker, 'seq_ns': 1, 'update_time': at, 'remain_days': days,
            'bid_yield': '2.0100', 'bid_vol': 10, 'bid_quote_type': 1, 'bid_vol_str': '+0',
            'ofr_yield': ofr, 'ofr_vol': 20, 'ofr_quote_type': 1, 'ofr_vol_str': clear}


def qt_quote(book, account, ticket, bond, price, *, broker='5'):
    fields = {'MsgType':'S','MarketIndicator':'4','QuoteType':'3','OwnQtNO':account,
              'NegotiationID':str(ticket),'TransType':'N','TransactTime':NOW.strftime('%Y%m%d-%H:%M:%S'),
              'SecurityID':bond.split('.')[0],'Symbol':'fixture','ExDestination':'XCFE','Operator':'2',
              'Side':'2','OfferPxType':'1','OfferPx':price,'OfferSize':'90000','OfrSettlType':'2','Intermediary':broker}
    assert book.ingest(fields,event_id=f'event-{ticket}',sequence=ticket)


@pytest.fixture(scope='module')
def field_market(tmp_path_factory):
    root=tmp_path_factory.mktemp('scoped-book')
    qb=QBSource()
    qb.brokers={1:'国际',2:'中诚',3:'平安',7:'上田',9:'上海国利货币经纪有限公司'}
    base={k:raw(k) for k in (1,2,3,7)}
    unrelated=raw(9,ofr='9.1000')
    for i in range(BONDS):
        tail=i-(BONDS-30)
        qb.dict[i]=(code(i),f'合成MTN{i}' if tail>=0 else f'合成SCP{i}')
        qb.book[i]=base.copy()
        if i >= BONDS - (PAIRS - 4*BONDS):
            qb.book[i][9]=unrelated
        if tail>=0:
            stamp={22:TODAY_OPEN-timedelta(seconds=1),23:NOW+timedelta(seconds=1),24:TODAY_OPEN}.get(tail,NOW)
            days={0:365,27:729,28:730,29:364}.get(tail,500)
            # static_row picks the newest row across brokers, not necessarily the target broker.
            qb.book[i]={broker:raw(broker,days=days) for broker in base}
            qb.book[i][9]=raw(9,ofr=f'{2.80-tail/100:.4f}',at=stamp,days=days,
                               clear='+0' if tail in (5,6) else '+1')
    # A better intrabond offer from an unwanted broker must never enter Guoli's board.
    qb.book[BONDS-3][7]=raw(7,ofr='9.50',days=729,clear='+0')
    assert len(qb.book)==BONDS and sum(map(len,qb.book.values()))==PAIRS
    def forbid_history(*args):
        raise AssertionError('a category query must not access per-bond trade history')
    qb._history=forbid_history
    control=QtControl(root/'qt.json',root,clock=NOW.timestamp)
    qt=QtQuoteBook(root/'private.sqlite',source_id='generated',account_owners={'A':'alice','B':'bob'},clock=NOW.timestamp)
    qt_quote(qt,'A',1,code(BONDS-4),'5.00')
    qt_quote(qt,'B',2,code(BONDS-3),'8.00')
    qt_quote(qt,'A',3,code(BONDS-8),'1.01')
    qt_quote(qt,'A',4,code(BONDS-7),'0.95',broker='7')
    control._book=qt
    control._connected=True
    control.state='streaming'
    control._seen={('A','1','2'),('B','2','2'),('A','3','2'),('A','4','2')}
    return MarketService(None,public_source=SimpleNamespace(source=qb,query_private=None),qt_provider=control)


def callback(tmp_path,market,owner,question):
    config=tmp_path/'config/settings.json'
    config.parent.mkdir(exist_ok=True)
    settings={'enabled':True,'app_key':'qa-only','capability_secret':'private-fixture-key','revision':'v1'}
    config.write_text(json.dumps(settings))
    config.chmod(0o600)
    wf=QAWorkflow(market,config_path=config,clock=NOW.timestamp)
    nonce,token=wf._capability(owner,settings,question)
    app=FastAPI()
    app.include_router(qa_router(SimpleNamespace(store=SimpleNamespace(db=SimpleNamespace(mysql=False))),market,None,wf))
    with TestClient(app) as http:
        response=http.post(TOOL_PATH,json={'action':'best','queries':[]},headers={'Authorization':'Bearer '+token})
    with wf._db() as db:
        run=db.execute('SELECT receipt,facts FROM qa_run WHERE nonce=? AND owner=?',(nonce,owner)).fetchone()
    if response.status_code==200:
        body=response.json()
        assert body['ok'] and body['receipt_id'] and run['receipt']==body['receipt_id']
        assert json.loads(run['facts'])==body['data']
    else:
        assert (run['receipt'],json.loads(run['facts']))==('',{})
    return response


def expected_for(owner,clearing):
    # Independent manual per-bond best offers, then an ascending bond ranking.
    prices={}
    for k in range(28):
        if k in (22,23) or (clearing and k in (5,6)):continue
        key=code(BONDS-30+k)
        prices[key]=max(prices.get(key,0),round(2.80-k/100,4))
    k,value=(26,5.0) if owner=='alice' else (27,8.0)
    prices[code(BONDS-30+k)]=value
    if owner=='alice':
        prices[code(BONDS-8)]=1.01
        if clearing:prices[code(BONDS-7)]=0.95
    return sorted(prices.items(),key=lambda p:(p[1],p[0]))


@pytest.mark.parametrize('owner,question,clearing',[
    ('alice',BROKER_QUESTION,False),
    ('bob',BROKER_QUESTION,False),
    ('alice','1–2Y中票只看ofr +1',True),
    ('alice','全市场只看ofr +1',True),
])
def test_exact_field_callback_and_complete_rank(tmp_path,field_market,owner,question,clearing):
    response=callback(tmp_path,field_market,owner,question)
    assert response.status_code==200
    groups=response.json()['data']['groups']
    assert len(groups)==1 and groups[0]['ranking_side']=='ofr'
    board=groups[0]
    expected=expected_for(owner,clearing)
    # Omitting term/type admits the two otherwise excluded endpoints.
    if question=='全市场只看ofr +1':
        expected=sorted(expected+[(code(BONDS-2),2.52),(code(BONDS-1),2.51)],key=lambda p:(p[1],p[0]))
    assert board['total']==len(expected) and board['truncated'] is True
    assert [(v['code'],v['ranking_yield']) for v in board['candidates']]==expected[:20]
    for item in board['candidates']:
        private=item['code'] in (code(BONDS-8),code(BONDS-7))
        assert item['ofr_source']==('QT' if private else '上海国利货币经纪有限公司')
        assert item['ofr_volume_wan']==(9 if private else 20)
        assert item['ofr_at']==(TODAY_OPEN if item['code']==code(BONDS-30+24) else NOW).isoformat()



def test_genuinely_over_capacity_refuses_instead_of_partial_receipt(tmp_path):
    qb=QBSource()
    qb.brokers={9:'国利'}
    quote=raw(9,ofr='2.1000')
    for i in range(100_001):
        qb.dict[i]=(str(800_000+i)+'.IB',f'合成MTN{i}')
        qb.book[i]={9:quote}
    market=MarketService(None,public_source=SimpleNamespace(source=qb,query_private=None))
    response=callback(tmp_path,market,'alice',BROKER_QUESTION)
    assert response.status_code==503


@pytest.mark.parametrize('earlier_first',[True,False])
@pytest.mark.parametrize('earlier_kind',['net_price','bid_only'])
@pytest.mark.parametrize('stale_days,with_static',[(None,False),(730,True)])
def test_unusable_dictionary_alias_does_not_hide_a_current_offer(tmp_path,earlier_first,earlier_kind,stale_days,with_static):
    qb=QBSource()
    qb.brokers={9:'国利'}
    key='777777.IB'
    for index,earlier in enumerate((earlier_first,not earlier_first)):
        qb.dict[index]=(key,'合成MTN01')
        quote=raw(9,ofr='2.0100',days=stale_days if earlier else 729,
                  at=NOW-timedelta(minutes=1) if earlier else NOW)
        if earlier and earlier_kind=='net_price':
            quote.update(bid_quote_type=2,ofr_quote_type=2,bid_net_price=99,ofr_net_price=100)
        elif earlier:
            # A real bid is a valid economic observation but offers no evidence for this Ofr request.
            quote['ofr_yield']=None
        qb.book[index]={9:quote}
    def static(_spec,_statuses,*,windcodes,codes,limit):
        assert key in windcodes and key in codes
        return [{'code':key,'name':'合成MTN01','bondType':'中票','residual_days':729}],1
    market=MarketService(None,public_source=SimpleNamespace(source=qb,query_private=static if with_static else None))
    response=callback(tmp_path,market,'alice',BROKER_QUESTION)
    assert response.status_code==200
    board=response.json()['data']['groups'][0]
    assert board['total']==1
    assert [(row['code'],row['ranking_yield']) for row in board['candidates']]==[(key,2.01)]


class PagedQuotes:
    """A historical page adapter that cannot provide a native in-memory snapshot."""
    def __init__(self,allowed):
        self.allowed=allowed
        self.total=allowed+5_007
        self.pages=0

    def page(self,owner,*,filter_spec,before=0,before_uni=0,limit=50):
        assert owner=='alice' and filter_spec['channel']=='best'
        self.pages+=1
        start=self.total-before+1 if before else 0
        if before:assert before_uni==f'P{start-1}.IB'
        rows=[{'code':f'P{i}.IB','name':f'合成MTN{i}','bondType':'中票',
               'residual_days':500,'flowId':self.total-i,'issueTime':int(NOW.timestamp()*1000)}
              for i in range(start,min(start+limit,self.total))]
        return {'data':rows,'total':self.total,'hasMore':start+len(rows)<self.total}

    def detail_provider(self,code):
        index=int(code.removeprefix('P').split('.')[0])
        # All securities match type/tenor, but the first 5,007 are offered by another broker.
        return {'quotes':[{'channel':'国利' if index>=5_007 else '中诚','best_ofr':'2.3',
                           'updated_at':NOW.timestamp(),'clearing':'+0','best_ofr_vol':'100'}]}


@pytest.mark.parametrize('n',[1,5_000,5_001])
def test_legacy_page_source_counts_matching_offers_before_its_limit(tmp_path,n):
    market=PagedQuotes(n)
    response=callback(tmp_path,market,'alice',BROKER_QUESTION)
    if n==5_001:
        assert response.status_code==503
    else:
        assert response.status_code==200
        board=response.json()['data']['groups'][0]
        assert board['total']==n and board['truncated']==(n>20)
        expected=sorted((f'P{i}.IB' for i in range(5_007,5_007+n)))[:20]
        assert [row['code'] for row in board['candidates']]==expected
    assert market.pages>10


@pytest.mark.parametrize('one_more',[False,True])
def test_capacity_counts_eligible_public_and_private_quotes_together(tmp_path,monkeypatch,one_more):
    from server import qa_market_candidates
    monkeypatch.setattr(qa_market_candidates,'MAX_RECORDS',2)
    qb=QBSource()
    qb.brokers={9:'国利',2:'中诚'}
    for i in range(1,5):
        qb.dict[i]=(f'{900000+i}.IB',f'合成MTN{i}')
        qb.book[i]={2:raw(2,ofr='3.1000',clear='+1')}
    qb.book[1][9]=raw(9,ofr='2.3000',clear='+1')
    qt=QtQuoteBook(tmp_path/'qt.sqlite',source_id='field',account_owners={'A':'alice','B':'bob'},clock=NOW.timestamp)
    qt_quote(qt,'A',1,'900002.IB','2.15')
    qt_quote(qt,'A',2,'900003.IB','1.10',broker='7')
    qt_quote(qt,'B',3,'900004.IB','0.99')
    if one_more:qt_quote(qt,'A',4,'900004.IB','2.20')
    market=MarketService(None,public_source=SimpleNamespace(source=qb,query_private=None),qt_provider=qt)
    response=callback(tmp_path,market,'alice','国利的1–2Y中票只看ofr +1')
    if one_more:
        assert response.status_code==503
    else:
        assert response.status_code==200
        board=response.json()['data']['groups'][0]
        assert board['total']==2
        assert [row['code'] for row in board['candidates']]==['900002.IB','900001.IB']

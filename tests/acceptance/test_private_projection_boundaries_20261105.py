"""Bounded supplemental gates, actual SQL/API; no live feed, send, or rebinding."""
from tests.market_source_support import qt_book
import importlib.util
import json
from pathlib import Path

import pytest

ROOT=Path(__file__).resolve().parents[2]
spec=importlib.util.spec_from_file_location('private_intent_base',ROOT/'tests/acceptance/test_private_intent_feed_independence_20261105.py')
base=importlib.util.module_from_spec(spec);spec.loader.exec_module(base)
intent_desk=base.intent_desk


def test_private_only_more_than_one_page_terminates_without_zero_cursor_loop_or_duplicates(intent_desk):
    case=intent_desk
    floors=case.repo.preferences('a')['floors']
    codes={base.CODE,base.FLOOR_CODE}
    for i in range(5):
        code=f'00030{i}.IB';codes.add(code)
        with base.market_cache.transaction() as tx:
            tx.execute('INSERT INTO bond_static(bond_uni_code,windcode,sec_name,tags) VALUES(?,?,?,?)',
                (str(300+i),code,'分页本人合成券'+str(i),'[]'))
        floors[code]={'kind':'yield','value':1+i/100,'revision':1}
    case.repo.save_preferences('a',{'floors':floors});case.empty()
    with case.login('a') as (_,client):
        cursor={};seen=[];cursors=set()
        for _ in range(10):
            r=client.get('/api/bonds',params={'limit':2,**cursor});assert r.status_code==200,r.text
            body=r.json();assert body['total']==len(codes)
            current=[row['code'] for row in body['data']]
            assert current and len(current)<=2
            assert not set(current)&set(seen);seen.extend(current)
            if not body['hasMore']:break
            key=(body['nextBefore'],str(body.get('nextUni','')))
            assert key[0]==-1 and key[1], 'Approved private-only cursor uses -1 and real uni identity'
            assert key not in cursors,'Private-only page cursor must advance, including equal/zero flow IDs'
            cursors.add(key);cursor={'before':key[0],'beforeUni':key[1]}
        else:pytest.fail('Private-only cursor did not terminate within bounded page count')
        assert set(seen)==codes and len(seen)==len(codes)
        resolved=client.post('/api/bonds/resolve',json={'selection':{'windcodes':sorted(codes)}})
        assert resolved.status_code==200 and {r['code'] for r in resolved.json()['data']}==codes
        from io import BytesIO
        from openpyxl import load_workbook
        exported=client.get('/api/bonds/export');assert exported.status_code==200
        sheet=load_workbook(BytesIO(exported.content),read_only=True).active
        exported_codes=[r[0] for r in sheet.iter_rows(min_row=2,values_only=True)]
        assert set(exported_codes)==codes and len(exported_codes)==len(codes)


def test_public_recovery_merges_same_bond_once_and_retains_private_values(intent_desk):
    case=intent_desk;case.empty()
    with case.login('a') as (_,client):
        before=client.get('/api/bonds').json()
        assert {r['code'] for r in before['data']}=={base.CODE,base.FLOOR_CODE}
        case.feed(7.1,7.2)
        restored=client.get('/api/bonds').json()
        assert restored['total']==before['total']==2
        assert len(restored['data'])==len({r['code'] for r in restored['data']})==2
        base.assert_own(restored['data'],'a')
        assert next(r for r in restored['data'] if r['code']==base.CODE)['ob']==7.1


@pytest.mark.parametrize('field,lo,hi', [('Bid','1','2'),('Ofr','3','4'),('买量','100','120'),('卖量','200','230')])
def test_public_price_and_volume_filters_never_match_private_intent_values(intent_desk,field,lo,hi):
    case=intent_desk;case.empty()
    selected={'prices':{field:{'lo':lo,'hi':hi}}}
    with case.login('a') as (_,client):
        for restore in (False,True):
            if restore:case.feed(7.1,7.2)
            r=client.get('/api/bonds',params={'filter':json.dumps(selected)})
            assert r.status_code==200,r.text
            assert r.json()['total']==0 and r.json()['data']==[]
            resolved=client.post('/api/bonds/resolve',json={'selection':{'windcodes':[base.CODE],'filter':selected}})
            assert resolved.status_code==200 and resolved.json()['data']==[]
        public={'prices':{field:{'lo':'7' if field in ('Bid','Ofr') else '7900','hi':'8' if field in ('Bid','Ofr') else '9100'}}}
        rows=client.get('/api/bonds',params={'filter':json.dumps(public)}).json()['data']
        base.assert_own(rows,'a')


def test_saved_unknown_code_cannot_create_a_bond_or_valuation_without_static_identity(intent_desk):
    case=intent_desk;unknown='UNREGISTERED.IB'
    floors=case.repo.preferences('a')['floors'];floors[unknown]={'kind':'bp','value':7,'revision':1}
    case.repo.save_preferences('a',{'floors':floors})
    group=case.repo.create_group('a',bond_code=unknown,our_side='BUY',target_volume='999',trade_day='2027-01-15',
        policy=base.LimitPolicy('ABSOLUTE','1.11'),send_allowed=False)
    case.repo.add_member('a',group,account_uid='synthetic-account-a',peer_uid='synthetic-unknown-peer')
    with case.login('a') as (_,client):
        rows=client.get('/api/bonds').json()['data'];base.assert_own(rows,'a')
        assert unknown not in {r['code'] for r in rows}
        r=client.post('/api/bonds/resolve',json={'selection':{'windcodes':[unknown]}})
        assert r.status_code==200 and r.json()['data']==[]
        r=client.get('/api/bond/'+unknown)
        assert r.status_code in (200,404) and r.json()['ok'] is False


def test_private_read_projection_does_not_write_public_cache_or_publish_private_websocket_rows(intent_desk,monkeypatch):
    case=intent_desk;case.empty()
    def cache():
        with base.market_cache.transaction() as tx:
            return {name:[tuple(row) for row in tx.execute('SELECT * FROM '+name).fetchall()] for name in ('quote_latest','quote_flow')}
    before=cache()
    with case.login('a') as (app,client):
        sent=[];publish=app.state.quote_hub.publish
        def observed(*args,**kwargs):sent.append((args,kwargs));return publish(*args,**kwargs)
        monkeypatch.setattr(app.state.quote_hub,'publish',observed)
        with client.websocket_connect('/ws/quote') as ws:
            ws.send_json({'op':'auth','token':client.headers['Authorization'][7:]})
            assert ws.receive_json()=={'op':'auth','ok':True}
            ws.send_json({'op':'sub','groups':['bond-all']});ws.send_json({'op':'ping'})
            assert ws.receive_json()['op']=='pong'
            client.get('/api/bonds')
            client.post('/api/bonds/resolve',json={'selection':{'windcodes':[base.CODE]}})
            client.get('/api/bond/'+base.CODE)
            assert cache()==before and sent==[]
            publish({'f':123,'u':'200','t':123,'bb':7.1,'bo':7.2,'ib':'PRIVATE-A-INTENT',
                     'ibv':'PRIVATE-A-VOLUME','s':{'bond_uni_code':'200','windcode':base.CODE,'sec_name':'真实静态合成券','floor':'PRIVATE-A-FLOOR'}},{'bond-all'})
            broadcast=ws.receive_json();assert broadcast['op']=='batch'
            assert broadcast['items'][0]['bb']==7.1
            assert 'PRIVATE-A-' not in json.dumps(broadcast)


def test_qt_view_requires_actual_qt_messages_not_private_instruction_rows(intent_desk,tmp_path):
    from server.qt_quotes import QtQuoteBook
    case=intent_desk;case.empty()
    with case.login('a') as (app,client):
        app.state.market.qt_provider=qt_book(QtQuoteBook(tmp_path/'empty-qt.sqlite',source_id='synthetic',
            account_owners={'synthetic-qt':'a'},clock=lambda:base.NOW))
        r=client.get('/api/bonds',params={'filter':'{"channel":"qt"}'})
        assert r.status_code==200 and r.json()['data']==[] and r.json()['total']==0


def test_public_bond_on_next_page_is_not_backfilled_as_private_on_current_page(intent_desk):
    case=intent_desk
    with base.market_cache.transaction() as tx:
        tx.execute('INSERT INTO bond_static(bond_uni_code,windcode,sec_name,tags) VALUES(?,?,?,?)',('300','000300.IB','仅本人第三券','[]'))
    floors=case.repo.preferences('a')['floors'];floors['000300.IB']={'kind':'yield','value':1.01,'revision':1}
    case.repo.save_preferences('a',{'floors':floors})
    with case.login('a') as (_,client):
        seen=[];cursor={}
        for _ in range(4):
            response=client.get('/api/bonds',params={'limit':1,**cursor});assert response.status_code==200
            body=response.json();assert body['total']==3
            assert len(body['data'])==1
            row=body['data'][0];assert row['code'] not in seen;seen.append(row['code'])
            if row['code'] in (base.CODE,base.FLOOR_CODE):assert row['ob']==2.1 and row['flowId']>0
            else:assert row['flowId']==-1 and row['ob'] is None
            if not body['hasMore']:break
            cursor={'before':body['nextBefore'],'beforeUni':body['nextUni']}
        assert set(seen)=={base.CODE,base.FLOOR_CODE,'000300.IB'}


def test_production_sql_private_projection_does_not_scan_static_all(intent_desk,monkeypatch):
    case=intent_desk;case.empty()
    def forbidden():raise AssertionError('Production private projection must use bounded static identity lookup, not static_all')
    monkeypatch.setattr(base.market_cache,'static_all',forbidden)
    with case.login('a') as (_,client):
        response=client.get('/api/bonds',params={'limit':1})
        assert response.status_code==200,response.text
        assert response.json()['total']==2 and len(response.json()['data'])==1
        base.assert_own(base.read_rows(client,'resolve'),'a',external_absent=True)


@pytest.mark.parametrize('invalid',['unknown-settlement','withdrawn'])
def test_incomparable_or_withdrawn_qt_record_cannot_remove_same_bond_private_values(intent_desk,tmp_path,invalid):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from server.qt_quotes import QtQuoteBook
    case=intent_desk;case.empty()
    book=QtQuoteBook(tmp_path/'invalid-qt.sqlite',source_id='synthetic',account_owners={'qt-a':'a'},clock=lambda:base.NOW)
    day=datetime.fromtimestamp(base.NOW,ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d')
    fields={'MsgType':'S','MarketIndicator':'4','QuoteType':'3','QuoteID':'-10000',
        'NegotiationID':'synthetic-unusable','OwnQtNO':'qt-a','Operator':'2','Side':'y','SecurityID':'000200',
        'Symbol':'本人双侧意向合成券','ExDestination':'XCFE','BidPxType':'1','BidPx':'8.11','BidSize':'10000000',
        'OfferPxType':'1','OfferPx':'9.22','OfferSize':'20000000','BidTradeDate':day,'OfrTradeDate':day,
        'TransactTime':day+'-10:00:00','TransType':'N','Intermediary':'2'}
    if invalid=='withdrawn':fields.update(BidSettlType='2',OfrSettlType='2')
    book.ingest(fields,event_id='synthetic-qt-1',sequence=1)
    if invalid=='withdrawn':book.ingest({**fields,'TransType':'Z'},event_id='synthetic-qt-2',sequence=2)
    with case.login('a') as (app,client):
        app.state.market.qt_provider=qt_book(book)
        all_quotes=client.get('/api/bonds').json()['data']
        base.assert_own(all_quotes,'a',external_absent=True)
        own=next(r for r in all_quotes if r['code']==base.CODE)
        assert all(own.get(k) is None for k in ('ob','oo','obv','oov'))
        qt=client.get('/api/bonds',params={'filter':'{"channel":"qt"}'}).json()['data']
        assert len(qt)==len(book.rows('a'))
        assert all(r['rowId'] in {x['rowId'] for x in book.rows('a')} for r in qt)
        mm=client.get('/api/bonds',params={'filter':'{"channel":"mm"}'}).json()
        assert mm['data']==[] and mm['total']==0

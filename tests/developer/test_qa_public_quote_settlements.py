"""Exercise the same QB projection as bond detail, and the signed QA callback on the normal routes."""
import base64
import io
import json
import re
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.qa_routes import qa_router
from server.qa_workflow import QAWorkflow
from server.qb_source import QBSource

SH = ZoneInfo('Asia/Shanghai')
NOW = datetime(2026, 12, 2, 16, 1, tzinfo=SH)


def broker(bid, ofr, *, channel=1, seconds=0, clearing='', kind=1):
    return dict(broker_id=channel, bid_yield=bid, ofr_yield=ofr, bid_quote_type=kind, ofr_quote_type=kind,
                bid_vol=None, ofr_vol=None, bid_vol_str=clearing, ofr_vol_str=clearing,
                update_time=(NOW - timedelta(seconds=seconds)).replace(tzinfo=None))


@pytest.fixture
def site(tmp_path):
    qb = QBSource()
    qb.code2uni = {'260205.IB':1, '230210.IB':2}
    qb.dict = {1:('260205.IB','26国开05'), 2:('230210.IB','23国开10')}
    qb._history = lambda uni: {'trades':[{'yield':9.1}], 'hist':{'valuation':7.5}}
    book_rows = [{'code':code, 'name':name, 'clearing':'+1', 'issueTime':int(NOW.timestamp()*1000),
                  'ib':6.25, 'io':6.15, 'val_yield':7.5} for code,name in qb.dict.values()]
    def page(owner, *, filter_spec, limit):
        assert owner == 'synthetic-owner'
        key=filter_spec['keyword'].casefold()
        return {'data':[row for row in book_rows if key in row['name'] or key in row['code'].casefold()]}
    market=SimpleNamespace(detail_provider=qb.detail, page=page, qt_provider=None)
    workflow=QAWorkflow(market, config_path=tmp_path/'config'/'qa.json', clock=lambda: NOW.timestamp())
    workflow.path.parent.mkdir()
    workflow.path.write_text(json.dumps(dict(enabled=True,base_url='http://127.0.0.1:1',tool_base_url='http://127.0.0.1:1',
                                              revision='r1',capability_secret='synthetic-secret',app_key='synthetic-dify')))
    workflow.path.chmod(0o600)
    app=FastAPI()
    @app.middleware('http')
    async def authenticate(request, next_handler):
        if request.headers.get('authorization') == 'Bearer signed-qa-user':
            request.state.user=SimpleNamespace(user_id='synthetic-owner')
        return await next_handler(request)
    app.include_router(qa_router(SimpleNamespace(store=SimpleNamespace(db=SimpleNamespace(mysql=False))),
                                 market, None, workflow))
    state=SimpleNamespace(action='latest',queries=['26国开05'],facts=None)
    with TestClient(app) as http:
        def open_dify(request, timeout):
            inputs=json.loads(request.data)['inputs']
            payload=inputs['capability'].split('.')[0]
            grant=json.loads(base64.urlsafe_b64decode(payload+'='*(-len(payload)%4)))
            assert set(grant)=={'owner','nonce','exp','revision'}
            reply=http.post('/api/agent/tools/qa_market/query',json={'action':state.action,'queries':state.queries},
                            headers={'Authorization':'Bearer '+inputs['capability']})
            assert reply.status_code==200, reply.status_code
            state.facts=reply.json()['data']['groups']
            raw=io.BytesIO(json.dumps({'data':{'status':'succeeded','outputs':{
                'receipt_id':reply.json()['receipt_id'], 'answer':'UNVERIFIED_PRICE_99'}}}).encode())
            raw.status=200
            return raw
        workflow.opener=SimpleNamespace(open=open_dify)
        def ask(question):
            reply=http.post('/api/qa',headers={'Authorization':'Bearer signed-qa-user'},json={'question':question})
            assert reply.status_code==200, (reply.status_code, reply.text[:100])
            answer=reply.json()['data']['answer']
            assert 'UNVERIFIED_PRICE_99' not in answer
            with workflow._db() as db:
                assert not db.execute('SELECT 1 FROM qa_run_settlement').fetchone()
            return answer
        yield qb, state, ask


def test_unlabelled_same_quote_as_detail_for_both_bonds(site):
    qb,state,ask=site
    qb.book={1:{1:broker(1.68,1.675)},2:{1:broker(2.1,None)}}
    state.queries=['26国开05','230210.ib']
    for code, expected in [('260205.IB',1.68),('230210.IB',2.1)]:
        assert qb.detail(code)['quotes'][0]['best_bid']==expected
    result=ask('26国开05 和 23国开10 最新报价')
    assert all(value in result for value in ['Bid 1.68%', 'Ofr 1.675%', 'Bid 2.1%', 'Ofr 未接入或缺失', '清算未知'])
    assert all(value not in result for value in ('6.25%', '6.15%', '7.5%', '9.1%'))


@pytest.mark.parametrize('source', [
    [], [broker(None,None)], [broker(1.68,1.675,kind=2)], [broker(1.68,1.675,seconds=17*3600)],
    [broker(1.68,1.675,seconds=-1)]])
def test_private_intent_valuation_trades_old_future_or_withdrawn_are_not_quotes(site, source):
    qb,state,ask=site
    qb.book={1:{item['broker_id']:item for item in source}}
    assert '暂无可核验的当日报价' in ask('26国开05 最新报价')


def test_explicit_clearing_cannot_be_expanded_by_dify(site):
    qb,state,ask=site
    qb.book={1:{1:broker(1.68,1.675),2:broker(1.9,None,channel=2,clearing='+1')}}
    result=ask('26国开05+0最新报价')
    assert '暂无可核验的当日报价' in result and '1.68%' not in result
    result=ask('26国开05，清算 T+1 的最新报价')
    assert 'Bid 1.9%' in result and '1.68%' not in result


@pytest.mark.parametrize(('action','expected','clearings','channels'), [
    ('latest',(1.70,1.66),(None,'+1'),(2,3)),
    ('best',(1.65,1.71),('+0',None),(1,4)),
])
def test_no_user_filter_selects_each_side_across_all_channels_and_settlements(site, action, expected, clearings, channels):
    qb,state,ask=site
    qb.book={1:{
        1:broker(1.65,None,channel=1,seconds=50,clearing='+0'),
        2:broker(1.70,None,channel=2,seconds=6),
        3:broker(None,1.66,channel=3,seconds=2,clearing='+1'),
        4:broker(None,1.71,channel=4,seconds=40),
        5:broker(1.68,1.69,channel=5,seconds=25,clearing='+1')}}
    state.action=action
    answer=ask('26国开05'+('最新' if action=='latest' else '最优')+'报价')
    row,=state.facts[0]['candidates']
    assert (row['bid'],row['ofr'])==expected
    for side, price, clearing, channel in zip(('bid','ofr'),expected,clearings,channels,strict=True):
        assert row[side+'_clearing']==clearing
        assert qb.broker_name(channel) in row[side+'_source']
        assert qb.broker_name(channel) in answer and f'{price:g}%' in answer
    assert '1.68%' not in answer and '1.69%' not in answer
    assert answer.count('清算未知') == 1
    known = next(speed for speed in clearings if speed is not None)
    assert len(re.findall(re.escape(known) + r'(?![0-9])', answer)) == 1
    assert not row.get('other_quotes')


def test_filter_on_first_bond_keeps_second_bond_unrestricted(site):
    qb,state,ask=site
    qb.book={
        1:{1:broker(1.91,1.68,seconds=4,clearing='+0'),2:broker(1.50,1.88,channel=2,clearing='+1')},
        2:{1:broker(2.21,None,seconds=4,clearing='+0'),2:broker(2.35,None,channel=2),
           3:broker(None,2.40,channel=3,clearing='+1')}}
    state.queries=['260205.IB','230210.IB +0']
    answer=ask('26国开05仅看+0；23国开10最新报价')
    a,b=[g['candidates'][0] for g in state.facts]
    assert (a['bid'],a['ofr'],a['bid_clearing'],a['ofr_clearing'])==(1.91,1.68,'+0','+0')
    assert (b['bid'],b['ofr'],b['bid_clearing'],b['ofr_clearing'])==(2.35,2.40,None,'+1')
    assert '1.5%' not in answer and '2.21%' not in answer


def test_multiple_bonds_keep_user_settlement_with_code_aliases(site):
    qb,state,ask=site
    qb.book={1:{1:broker(1.7,None,clearing='+0'),2:broker(1.9,None,channel=2,clearing='+1')},
             2:{1:broker(2.2,None,clearing='+0'),2:broker(None,2.3,channel=2,clearing='+1')}}
    state.queries=['260205.ib','230210.IB']
    answer=ask('26国开05 +0 和 23国开10 +1 的报价')
    assert 'Bid 1.7%' in answer and 'Ofr 2.3%' in answer
    assert 'Bid 1.9%' not in answer and 'Bid 2.2%' not in answer


def test_model_added_settlement_cannot_restrict_an_unfiltered_request(site):
    qb,state,ask=site
    qb.book={1:{1:broker(1.68,1.675),2:broker(1.9,None,seconds=2,channel=2,clearing='+1')}}
    state.queries=['26国开05 +0']
    answer=ask('26国开05最新报价')
    assert 'Bid 1.68%' in answer and 'Ofr 1.675%' in answer and '1.9%' not in answer
    # An unsolicited model filter cannot broaden the authenticated +1 request either.
    answer=ask('26国开05 +1 最新报价')
    assert '1.9%' in answer and '1.68%' not in answer


def test_model_broad_keyword_does_not_share_another_bonds_filter(site):
    qb,state,ask=site
    qb.book={1:{1:broker(1.65,None,clearing='+0')},
             2:{1:broker(2.21,None,seconds=5,clearing='+0'),2:broker(2.35,None,channel=2)}}
    state.queries=['国开']
    ask('26国开05只看+0；23国开10最新报价')
    rows={r['code']:r for r in state.facts[0]['candidates']}
    assert rows['260205.IB']['bid']==1.65
    assert rows['230210.IB']['bid']==2.35

"""Authenticated QA lookup over synthetic public bonds, genuine broker rows and the real renderer."""
from datetime import datetime, timedelta
import json
import re
import threading
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from server import market_cache
from server.market import MarketService
from server.market_filters import matches
from server.qa_workflow import QAWorkflow
from server.qb_source import QBSource
from server.quote_runtime import QBMarket


NOW = datetime(2026, 12, 2, 16, 1, tzinfo=ZoneInfo('Asia/Shanghai'))
CODE = re.compile(r'\b(9[0-9]{5}\.IB)\b', re.I)


def levels(bid, ofr, *, broker=9, ago=0, clearing=''):
    return dict(broker_id=broker, bid_yield=bid, ofr_yield=ofr, bid_quote_type=1, ofr_quote_type=1,
                bid_vol=None, ofr_vol=None, bid_vol_str=clearing, ofr_vol_str=clearing,
                update_time=(NOW-timedelta(seconds=ago)).replace(tzinfo=None))


class PublicRows:
    def __init__(self, qb=None):
        self.rows=[]
        self.qb=qb if qb is not None else QBSource()
        self.qb.book_day=NOW.date()
        self.qb.brokers={9:'国利',2:'中诚'}
        self.qb._history=lambda _: {'trades':[], 'hist':{}}

    def add(self, number, days, kind, *quotes):
        code=f'{900000+number}.IB'
        name=f'合成{number:03d}' + ('MTN' if kind=='中票' else '')
        self.rows.append(dict(code=code,name=name,bondUniCode=number,flowId=10000-number,
                              issueTime=int(NOW.timestamp()*1000)-number,bondType=kind,
                              residual_days=days,term='',clearing=None))
        self.qb.dict[number]=(code,name)
        self.qb.code2uni[code]=number
        self.qb.book[number]={q['broker_id']:{**q,'remain_days':days} for q in quotes}
        return code

    def query_private(self, *args, **kwargs):
        return [],0

    def query(self, filters, statuses, *, before=0, before_uni=0, limit=50, codes=None,
              excluded=(), private_codes=()):
        rows=[r for r in self.rows if matches(r, filters) and (codes is None or r['code'] in codes)
              and r['code'] not in excluded]
        eligible=[r for r in rows if not before or (r['issueTime'],r['bondUniCode']) < (before,before_uni)]
        return eligible[:limit],len(rows)


@pytest.fixture(params=['page','native'])
def conditional_qa(tmp_path,request,monkeypatch):
    db=None
    calls={'snapshots':0,'history':0}
    if request.param=='native':
        monkeypatch.setattr(market_cache,'_conn',None)
        monkeypatch.setattr(market_cache,'_path',None)
        monkeypatch.setattr(market_cache,'_readers',threading.local())
        provider=QBMarket(str(tmp_path/'book.db'))
        db=market_cache._conn
        source=PublicRows(provider.source)
        snapshot=source.qb.qa_quote_snapshot
        def snapshot_read(capacity):
            calls['snapshots']+=1
            return snapshot(capacity)
        def reject_history(uni):
            calls['history']+=1
            raise AssertionError('Ranking must not query per-bond trade history')
        monkeypatch.setattr(source.qb,'qa_quote_snapshot',snapshot_read)
        monkeypatch.setattr(source.qb,'_history',reject_history)
    else:
        provider=source=PublicRows()
    market=MarketService(SimpleNamespace(market_overlays=lambda owner:({},{})), public_source=provider,
                         detail_provider=source.qb.detail,brokers_provider=source.qb.broker_choices)
    flow=QAWorkflow(market,config_path=tmp_path/'config'/'qa.json',clock=lambda:NOW.timestamp())
    flow.path.parent.mkdir()
    flow.path.write_text(json.dumps(dict(enabled=True,base_url='http://127.0.0.1:1',tool_base_url='http://127.0.0.1:1',
                                         revision='test',capability_secret='synthetic-secret',app_key='synthetic-app')))
    flow.path.chmod(0o600)
    def ask(question, action='best', words=None):
        _,token=flow._capability('private-qa-owner',flow._load(),question)
        result=flow.read_market(token,{'action':action,'queries':['行情'] if words is None else words})
        ask.groups=result['data']['groups']
        return flow.render(result['data'])['answer']
    yield source,ask
    if db is not None:
        db.close()
        assert calls['snapshots'] >= 1 and calls['history'] == 0


def one_side(answer, side):
    assert re.search(r'(?i)(?<![a-z])'+side+r'(?![a-z])',answer)
    absent='ofr' if side=='bid' else 'bid'
    assert not re.search(r'(?i)(?<![a-z])'+absent+r'(?![a-z])',answer)
    return list(dict.fromkeys(CODE.findall(answer)))


@pytest.mark.parametrize(('lo_hi','kind','direction','side','expected'), [
    ('1–2Y','中期票据','只看买价','bid',[2,1]),
    ('1-3y','中票','仅 bid','bid',[4,3,2,1]),
    ('1至2年','中票','只看卖价','ofr',[1,2]),
    ('1–3Y','中期票据','仅Ofr','ofr',[1,2,3,4]),
])
def test_market_conditions_boundaries_and_direction(conditional_qa,lo_hi,kind,direction,side,expected):
    source,ask=conditional_qa
    days=[365,729,730,1094,1095,364,630,None]
    for i,day in enumerate(days,1):
        # The stronger rival broker and the wrong bond class are intentional decoys.
        source.add(i,day,'公司债' if i==7 else '中票',levels(1+i/10,2+i/10),levels(.01,8.99,broker=2))
    answer=ask(f'国利，{lo_hi} {kind}，{direction}，最优报价')
    assert one_side(answer,side)==[f'{900000+i}.IB' for i in expected]
    assert '中诚' not in answer and '8.99%' not in answer and '0.01%' not in answer


@pytest.mark.parametrize(('action','words'),[('smalltalk',[]),('best',['行情'])])
def test_no_bond_name_old_and_new_workflow_callback_shapes(conditional_qa,action,words):
    source,ask=conditional_qa
    source.add(1,500,'中票',levels(None,2.31))
    source.add(2,500,'中票',levels(None,9.87,broker=2))
    answer=ask('国利1–2y中期票据仅Ofr最优报价',action,words)
    assert one_side(answer,'ofr')==['900001.IB']
    assert '2.31%' in answer and '9.87%' not in answer


def test_omitted_filters_do_not_narrow_keyword_or_unnamed_market(conditional_qa):
    source,ask=conditional_qa
    source.add(1,None,'公司债',levels(3.05,None,broker=2,clearing='+1'))
    source.add(2,3650,'中票',levels(2.02,None))
    # No broker, maturity, clearing or bond-type restriction in the actual question.
    answer=ask('全市场，只看Bid，最优报价')
    assert one_side(answer,'bid')==['900001.IB','900002.IB']
    assert '3.05%' in answer and '中诚' in answer
    named=ask('合成001只看买价', words=['合成001'])
    assert one_side(named,'bid')==['900001.IB']


def test_rank_entire_universe_before_limiting_and_rank_sides_independently(conditional_qa):
    source,ask=conditional_qa
    for i in range(1,47):
        # Best within one bond is min Bid / max Ofr. Across bonds ranks reverse.
        bid=6.0 if i==41 else 5.0 if i==21 else 2+i/1000
        ofr=0.9 if i==43 else 1.1 if i==23 else 2+i/1000
        source.add(i,500,'中票',levels(None if i==43 else bid,None if i==41 else ofr),
                   levels(.01,9.99,broker=2))
    for side,winners,absent in [('bid',['900041.IB','900021.IB'],'900043.IB'),
                                ('ofr',['900043.IB','900023.IB'],'900041.IB')]:
        answer=ask('国利全市场1-3Y中票，只看'+side+'最优报价')
        codes=one_side(answer,side)
        assert codes[:2]==winners and absent not in codes
        group,=ask.groups
        assert group['ranking_side']==side
        opposite='ofr' if side=='bid' else 'bid'
        assert [r['code'] for r in group['candidates'][:2]]==winners
        assert all(r.get(opposite) is None and r['ranking_yield']==r[side] for r in group['candidates'])
    answer=ask('国利1–3y中票最优报价，分别列出Bid和Ofr')
    sections={}
    current=None
    for line in answer.splitlines():
        found=CODE.findall(line)
        if not found:
            if re.search(r'(?<![a-z])bid(?![a-z])',line,re.I) and not re.search(r'(?<![a-z])ofr(?![a-z])',line,re.I):
                current='bid'
            elif re.search(r'(?<![a-z])ofr(?![a-z])',line,re.I) and not re.search(r'(?<![a-z])bid(?![a-z])',line,re.I):
                current='ofr'
        elif current:
            sections.setdefault(current,[]).extend(found)
    assert sections['bid'][:2]==['900041.IB','900021.IB']
    assert sections['ofr'][:2]==['900043.IB','900023.IB']


@pytest.mark.parametrize('side',['bid','ofr'])
def test_cross_bond_sort_keeps_detail_side_winner_inside_each_bond(conditional_qa,side):
    source,ask=conditional_qa
    source.add(1,560,'中票',levels(5.0,1.0),levels(1.0,7.0,broker=2))
    source.add(2,560,'中票',levels(2.0,4.0))
    result=ask('全市场1-2y中票最优报价，只看'+side)
    assert one_side(result,side)==['900002.IB','900001.IB']


def test_named_bond_filters_source_before_latest_side(conditional_qa):
    source,ask=conditional_qa
    source.add(1,600,'中票',levels(2.1,2.05,ago=15),levels(2.5,2.98,broker=2))
    answer=ask('合成001国利最新报价，只看卖价',action='latest',words=['合成001'])
    assert one_side(answer,'ofr')==['900001.IB']
    assert '国利' in answer and '2.05%' in answer and '中诚' not in answer and '2.98%' not in answer


def test_model_cannot_insert_unnamed_broker_tenor_or_type_into_all_market_question(conditional_qa):
    source,ask=conditional_qa
    source.add(1,None,'公司债',levels(3.05,None,broker=2))
    source.add(2,500,'中票',levels(2.02,None))
    answer=ask('查全市场最优报价，只要Bid',words=['国利 1-2y 中票'])
    assert one_side(answer,'bid')==['900001.IB','900002.IB']


def test_two_selected_brokers_do_not_admit_a_third_better_quote(conditional_qa):
    source,ask=conditional_qa
    source.qb.brokers[3]='平安'
    source.add(1,500,'中票',levels(2.22,3.33),levels(1.95,4.44,broker=2),levels(.01,9.99,broker=3))
    answer=ask('合成001，国利或中诚，最优买价',words=['合成001'])
    assert one_side(answer,'bid')==['900001.IB']
    assert '1.95%' in answer and '中诚' in answer and '平安' not in answer


def test_broker_characters_inside_exact_bond_name_do_not_limit_the_source(conditional_qa):
    source,ask=conditional_qa
    code=source.add(1,600,'中票',levels(None,2.05,ago=15),levels(None,2.85,broker=2))
    source.rows[0]['name']='26国利MTN003'
    source.qb.dict[1]=(code,'26国利MTN003')
    answer=ask('26国利MTN003最新报价，仅Ofr',action='latest',words=['26国利MTN003'])
    assert one_side(answer,'ofr')==[code]
    assert '2.85%' in answer and '中诚' in answer


def test_classification_applies_explicit_settlement_only_alongside_all_other_filters(conditional_qa):
    source,ask=conditional_qa
    source.add(1,500,'中票',levels(None,1.70,clearing='+0'),levels(None,.30,broker=2,clearing='+0'))
    source.add(2,500,'中票',levels(None,1.66))
    source.add(3,500,'中票',levels(None,1.55,clearing='+1'))
    source.add(4,730,'中票',levels(None,.89,clearing='+0'))
    source.add(5,400,'公司债',levels(None,.88,clearing='+0'))
    limited=ask('国利 1–2Y 中票 +0 只看 Ofr')
    assert one_side(limited,'ofr')==['900001.IB']
    assert '1.7%' in limited and '+0' in limited and '中诚' not in limited
    unrestricted=ask('国利 1–2Y 中票 只看 Ofr',words=['行情 +0'])
    assert one_side(unrestricted,'ofr')==['900003.IB','900002.IB','900001.IB']
    assert '1.55%' in unrestricted and '1.66%' in unrestricted and '1.7%' in unrestricted

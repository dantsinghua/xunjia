from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from server.qa_conditions import QuoteConditions
from server.qa_market_candidates import iter_candidate_quotes
from server.qa_quote_selection import ZONE
from server.qa_rankings import ranked_groups
from server.qa_workflow import WorkflowError
from server.qb_source import QBSource
from server.qt_quotes import QtQuoteBook

NOW = datetime(2031, 5, 7, 15, tzinfo=ZONE)


def add_qb(source, key, code, *, bid='2.0', ofr='2.2', broker=9, days=730, stamp=NOW, kind=1):
    source.dict[key]=(f'{code}.IB',f'31测试MTN{code}')
    source.book.setdefault(key,{})[broker]={'broker_id':broker,'seq_ns':key,'update_time':stamp,
        'bid_yield':bid,'ofr_yield':ofr,'bid_vol':200,'ofr_vol':500,'bid_quote_type':kind,
        'ofr_quote_type':kind,'remain_days':days,'tenor':None,'bid_vol_str':'+0','ofr_vol_str':'+0'}


def market(qb, qt=None, lookup=None):
    qb.brokers={9:'国利',2:'中诚'}
    def history_forbidden(*args):raise AssertionError('history must not run for market ranking')
    qb._history=history_forbidden
    return SimpleNamespace(public_source=SimpleNamespace(source=qb),qt_provider=qt,static_lookup=lookup,
                           detail_provider=history_forbidden)


def records(service,owner='alice',conditions=None):
    return list(iter_candidate_quotes(service,owner,'',conditions or QuoteConditions(),NOW.timestamp()))


def test_native_qb_uses_global_board_before_limit_and_no_history():
    qb=QBSource()
    for n in range(1,602):
        add_qb(qb,n,str(100000+n),bid='4.9' if n==601 else '2.0',ofr='0.8' if n==601 else '1.9')
    cond=QuoteConditions(brokers=('国利','中诚'),bond_types=('中票','短融'),min_years=1,max_years=3)
    rows=records(market(qb),conditions=cond)
    boards=ranked_groups(rows,'','',cond,'best')
    assert len(rows)==601
    for board in boards:
        assert board['total']==601 and len(board['candidates'])==20 and board['truncated']
        assert board['candidates'][0]['code']=='100601.IB'


def test_native_aliases_keep_both_sources_and_current_tenor():
    qb=QBSource();add_qb(qb,1,'200001',bid='1.8',broker=9)
    add_qb(qb,2,'200001',bid='3.8',broker=2)
    calls=[]
    def static(f,status,*,windcodes,codes,limit):
        calls.append(tuple(codes))
        return [{'code':'200001.IB','bondType':'中期票据','residual_days':3650}],1
    cond=QuoteConditions(min_years=1,max_years=3,bond_types=('中票',))
    rows=records(market(qb,lookup=static),conditions=cond)
    assert len(rows)==1 and {x['broker'] for x in rows[0][1]}=={'国利','中诚'}
    assert {x['bid'] for x in rows[0][1]}=={1.8,3.8} and rows[0][0]['residual_days']==730


def add_qt(book,owner_code,index,bond,bid,*,price_type='1',day=NOW):
    book.ingest({'MsgType':'S','MarketIndicator':'4','QuoteType':'3','OwnQtNO':owner_code,
                 'NegotiationID':str(index),'TransType':'N','TransactTime':day.strftime('%Y%m%d-%H:%M:%S'),
                 'SecurityID':bond,'Symbol':'31短融测试','ExDestination':'XCFE','Operator':'2','Side':'1',
                 'BidPxType':price_type,'BidPx':bid,'BidSize':'50000','BidSettlType':'1','Intermediary':'5'},
                event_id=f'p{index}',sequence=index)


def test_qt_actual_book_excludes_foreign_owner_expired_and_non_yield(tmp_path):
    qt=QtQuoteBook(tmp_path/'qt.db',source_id='local',account_owners={'A':'alice','B':'bob'},clock=NOW.timestamp)
    add_qt(qt,'A',1,'200001','2.25');add_qt(qt,'B',2,'200002','9.99')
    add_qt(qt,'A',3,'200003','99',price_type='2')
    add_qt(qt,'A',4,'200004','7',day=NOW-timedelta(days=1))
    qb=QBSource();add_qb(qb,1,'200001',bid='2.05')
    svc=market(qb,qt)
    seen={row['code']:quotes for row,quotes in records(svc)}
    assert set(seen)=={'200001.IB'}
    private=[q for q in seen['200001.IB'] if q['source']=='QT']
    assert len(private)==1 and private[0]['broker']=='国利' and private[0]['bid_volume_wan']==5
    assert {r['code'] for r,_ in records(svc,'bob')}=={'200001.IB','200002.IB'}


def test_invalid_market_bands_and_non_yield_values_are_excluded():
    qb=QBSource()
    for n,days in enumerate((None,364,365,1094,1095),1):add_qb(qb,n,str(n),days=days)
    add_qb(qb,9,'9',stamp=NOW+timedelta(minutes=1))
    add_qb(qb,10,'10',kind=99)
    cond=QuoteConditions(min_years=1,max_years=3,bond_types=('中票',))
    assert {r['code'] for r,_ in records(market(qb),conditions=cond)}=={'3.IB','4.IB'}


def test_native_capacity_refuses_instead_of_partial_leaderboard(monkeypatch):
    from server import qa_market_candidates
    monkeypatch.setattr(qa_market_candidates,'MAX_RECORDS',1)
    qb=QBSource();add_qb(qb,1,'1');add_qb(qb,2,'2')
    with pytest.raises(WorkflowError,match='QA_QUOTE_CAPACITY_EXCEEDED'):records(market(qb))

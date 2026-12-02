"""报价簿按业务事件重放；列表页、深页选择与最优价遵循同一归属。"""
from tests.market_source_support import public_book, qt_book
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from server.market import MarketService
from server.qt_quotes import QtQuoteBook


def book(path):
    now = datetime(2026, 11, 29, 12, tzinfo=ZoneInfo('Asia/Shanghai'))
    return QtQuoteBook(path, source_id='screen', account_owners={'ours':'alice','other':'bob'}, clock=now.timestamp)


def event(op='H', seq_time='10:10:10', **extra):
    values = dict(MsgType='S', MarketIndicator='4', QuoteType='3', OwnQtNO='ours',
                  NegotiationID='one', TransactTime='20261129-' + seq_time, TransType=op, Operator='2')
    if op in ('N','H'):
        values.update(SecurityID='B1', Symbol='sample', ExDestination='XSHG', Side='1',
                      BidPxType='1', BidPx='1.90', BidSettlType='1')
    return {**values, **extra}


def market(b):
    public = dict(code='B1.SH', name='sample', flowId=3, bondUniCode='32', clearing='+0',
                  ob='2.10', issuerRating='AA', bondRating='AAA', term='3Y', tags=['绿色债'])
    return MarketService(SimpleNamespace(market_overlays=lambda _: ({},{})), qt_provider=qt_book(b),
                         public_source=public_book(lambda *_: [public]))


@pytest.mark.parametrize('operation', ['S','Z'])
@pytest.mark.parametrize('detail', ['1','2','7','8'])
@pytest.mark.parametrize('journal', [True,False])
def test_global_end_and_economic_snapshot_converge(tmp_path, operation, detail, journal):
    operator = '1' if detail in ('1','7') else '2'
    for close_time in ('10:00:01','10:20:01'):
        events = [event(Operator=operator), event(operation, close_time, Operator=operator, TransTypeDtl=detail)]
        for index, order in enumerate((events, list(reversed(events)))):
            path = tmp_path / f'{close_time.replace(":","")}-{index}.sqlite'
            b = book(path)
            for raw in order * 2:
                if journal:
                    b.ingest(raw,event_id=raw['TransType'],sequence=2 if raw['TransType']=='H' else 3)
                else:
                    b.ingest_fix(raw)
            b = book(path)
            row, = b.rows('alice')
            assert (row['qt_status'],row['ob'],row['qt_compare_reasons']['bid'])==('ENDED','1.90','ENDED')
            assert b.rows('bob')==[]
            b.ingest_fix(event('Z', '10:50:01', Operator=operator, TransTypeDtl='3' if operator=='1' else '4'))
            assert b.rows('alice')[0]['qt_status']=='ENDED'


def test_restore_from_event_history_and_stable_row_identity(tmp_path):
    b = book(tmp_path/'quotes')
    b.ingest_fix(event())
    b.ingest_fix(event('Z','10:05:00',TransTypeDtl='2'))
    before = b.rows('alice')
    with b.db() as db:
        original = [tuple(r) for r in db.execute('SELECT id,source_seq,digest FROM qt_event ORDER BY id')]
        db.execute("DELETE FROM qt_meta WHERE key='projection_v2'")
        db.execute("DELETE FROM qt_terminal")
        db.execute("UPDATE qt_current SET status='ACTIVE'")
        db.execute("INSERT INTO qt_meta VALUES('journal','original offset')")
    recovered = book(b.path)
    assert recovered.rows('alice') == before
    with recovered.db() as db:
        assert original == [tuple(r) for r in db.execute('SELECT id,source_seq,digest FROM qt_event ORDER BY id')]
        assert db.execute("SELECT value FROM qt_meta WHERE key='journal'").fetchone()[0] == 'original offset'
    assert book(b.path).rows('alice')==before


def test_large_book_can_page_select_and_merge_without_cross_owner_data(tmp_path):
    b = book(tmp_path/'quotes')
    m = market(b)
    b.MAX_ROWS = m.MAX_SELECTION = 4
    for i in range(13):
        b.ingest_fix(event(NegotiationID=str(i), BidPx=str(2+i)))
        if i>1:
            b.ingest_fix(event('Z', '10:30:00', NegotiationID=str(i), TransTypeDtl='2'))
    b.ingest_fix(event(OwnQtNO='other', NegotiationID='foreign', BidPx='0.5'))
    selection = {'channel':'qt','groups':['bond-rating_AAA']}
    current = m.page('alice',filter_spec=selection,limit=2)
    ids = []
    while True:
        assert current['total']==13
        ids.extend(row['rowId'] for row in current['data'])
        if not current['hasMore']:break
        current = m.page('alice',filter_spec=selection,limit=2,before=current['nextBefore'],before_uni=current['nextUni'])
    assert len(set(ids))==13
    for f in ({'channel':'qt'},selection):
        rows=m.resolve('alice',{'filter':f,'rowIds':[ids[-1]]})
        assert [r['rowId'] for r in rows]==ids[-1:]
        assert rows[0]['issuerRating']=='AA' and rows[0]['tags']==['绿色债'] and rows[0]['term']=='3Y'
        assert m.resolve('bob',{'filter':f,'rowIds':[ids[-1]]})==[]
    best = m.page('alice',filter_spec={'channel':'best'})['data'][0]
    assert best['ob']=='2' and best['winning_bid']['source']=='QT'
    assert best['qt_excluded']['ENDED']==22 and best['flowId']>13
    with pytest.raises(ValueError):
        m.resolve('alice',{'filter':selection,'selectAll':True})

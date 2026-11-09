"""Actual current Vue tables in every mode; intercepted synthetic HTTP/WS only."""
import json
from urllib.parse import parse_qs,urlsplit

import pytest
from playwright.sync_api import expect

from server.qt_quotes import COLUMNS

BROKERS=[(1,'国际'),(2,'中诚'),(3,'平安'),(7,'上田'),(8,'信唐'),(9,'国利')]
MODES=[('best',''),('qt',''),('broker','best'),*[('broker',str(key)) for key,_ in BROKERS],('mm','')]


@pytest.mark.parametrize('mode,broker',MODES)
def test_all_modes_and_every_broker_render_the_same_four_internal_intent_values(ui,mode,broker):
    page,url,*_=ui
    captured=[]
    def fulfill(route,value):route.fulfill(status=200,content_type='application/json',body=json.dumps(value,ensure_ascii=False))
    page.route('**/api/brokers',lambda route:fulfill(route,{'ok':True,'data':[{'id':key,'name':name} for key,name in BROKERS]}))
    def quote(route):
        query=parse_qs(urlsplit(route.request.url).query)
        selected=json.loads(query.get('filter',['{}'])[0]);captured.append(selected)
        channel=selected.get('channel','best');selected_broker=selected.get('broker','')
        row={'code':'000001.IB','name':'合成模式-'+channel+'-'+(selected_broker or 'all'),
            'bondUniCode':'1','flowId':100,'status':'待询价','tags':[],
            'ibv':'111','ib':'1.2345','io':'3.4567','iov':'222',
            'obv':'777','ob':'2.3456','oo':'4.5678','oov':'888','obs':'外部买方','oos':'外部卖方',
            'has_active_intent':True}
        if channel=='qt':
            row.update(rowId='qt-'+'1'*64,qt_status='ACTIVE',qt_fields={
                'NegotiationID':'synthetic-dialogue','BidPx':'8.1111','OfferPx':'9.2222'})
        fulfill(route,{'ok':True,'data':[row],'total':1,'hasMore':False,'nextBefore':0,'nextUni':0,
            'source':'qt_private' if channel=='qt' else 'public','privateCombined':False,
            'qtColumns':COLUMNS if channel=='qt' else []})
    page.route('**/api/bonds?*',quote)
    page.route('**/api/bonds/resolve',lambda route:fulfill(route,{'ok':True,'data':[]}))
    page.goto(url+'/#/quote')
    expect(page.get_by_test_id('quote-common-table').locator('.mkt-row')).to_have_count(1)
    if mode!='best':
        page.get_by_text({'qt':'QT意向','broker':'经纪商','mm':'做市商'}[mode],exact=True).click()
    if mode=='broker':
        page.get_by_test_id('broker-current').click()
        page.locator('[data-testid="broker-option"][data-broker-id="'+broker+'"]').click()
    if mode=='qt':
        table=page.get_by_test_id('qt-detail-table');row=table.get_by_test_id('qt-detail-row')
        expect(row).to_contain_text('合成模式-qt-all')
        assert table.locator('thead th').all_text_contents()[1:5]==['bid vol（万）','bid底价','ofr底价','ofr vol（万）']
        cells=row.locator('td')
        for index,value in enumerate(['111','1.2345','3.4567','222'],start=1):expect(cells.nth(index)).to_have_text(value)
        expect(row.locator('[data-qt-field="BidPx"]')).to_have_text('8.1111')
        expect(row.locator('[data-qt-field="OfferPx"]')).to_have_text('9.2222')
    else:
        table=page.get_by_test_id('quote-common-table');row=table.locator('.mkt-row')
        expect(row).to_contain_text('合成模式-'+mode+'-'+(broker or 'all'))
        expect(table.locator('th.grp.intent')).to_have_attribute('colspan','4')
        assert table.locator('thead tr').nth(1).locator('th').all_text_contents()[2:6]==['bid-vol','bid 底价','ofr 底价','ofr-vol']
        cells=row.locator('td')
        for index,value in enumerate(['111','1.2345','3.4567','222'],start=3):expect(cells.nth(index)).to_have_text(value)
        expect(cells.nth(8)).to_have_text('777');expect(cells.nth(11)).to_have_text('888')
    assert captured[-1]['channel']==mode
    assert captured[-1]['broker']==broker

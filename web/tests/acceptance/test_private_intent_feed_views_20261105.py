"""Real Vue + real API/SQL with no external quote rows, only synthetic identity."""
import importlib.util
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

ROOT=Path(__file__).resolve().parents[3]
spec=importlib.util.spec_from_file_location('private_intent_api_fixture',ROOT/'tests/acceptance/test_private_intent_feed_independence_20261105.py')
backend=importlib.util.module_from_spec(spec);spec.loader.exec_module(backend)
intent_desk=backend.intent_desk


def bridge(page,client):
    observed=[]
    paths={'/api/auth/me','/api/im/links','/api/bonds','/api/bonds/resolve','/api/bond/'+backend.CODE,
           '/api/strategy','/api/im/inquiry/floor','/api/im/rfq/status','/api/monitor/counterparties'}
    def route(r):
        request=r.request;parsed=urlsplit(request.url)
        if parsed.path not in paths:r.fallback();return
        response=client.request(request.method,parsed.path+('?' +parsed.query if parsed.query else ''),content=request.post_data,
            headers={'content-type':'application/json'} if request.post_data else {})
        observed.append((request.method,parsed.path,response.status_code))
        r.fulfill(status=response.status_code,body=response.content,content_type=response.headers.get('content-type','application/json'))
    page.route('**/api/**',route)
    return observed


@pytest.mark.parametrize('owner',['a','b'])
@pytest.mark.parametrize('feed',['empty','stopped','restored'])
def test_owner_four_columns_have_an_entry_without_external_quotes(ui,intent_desk,owner,feed):
    page,url,*_=ui;case=intent_desk
    case.empty();case.state['stopped']=feed=='stopped'
    if feed=='restored':case.feed(7.1,7.2)
    with case.login(owner) as (_,client):
        observed=bridge(page,client)
        page.goto(url+'/#/quote')
        row=page.locator('.mkt-row',has_text='本人双侧意向合成券')
        expect(row).to_have_count(1)
        expected=backend.EXPECTED[owner]
        cells=row.locator('td')
        for index,value in zip((3,4,5,6),(expected[1],expected[0],expected[2],expected[3])):
            expect(cells.nth(index)).to_have_text(value)
        if feed!='restored':
            for index in (8,9,10,11):expect(cells.nth(index)).to_have_text('—')
        row.locator('.name').click()
        expect(page.locator('.bond-mdl .side-card.bid')).to_contain_text(expected[0])
        expect(page.locator('.bond-mdl .side-card.ofr')).to_contain_text(expected[2])
        assert not any(method=='POST' and ('send' in path or 'preview' in path) for method,path,_ in observed)


def test_missing_valuation_displays_saved_bp_and_waiting_state_not_external_yield(ui,intent_desk):
    page,url,*_=ui;case=intent_desk
    case.repo.save_preferences('a',{'floors':{backend.FLOOR_CODE:{'kind':'bp','value':7,'revision':2}}})
    with backend.market_cache.transaction() as tx:
        tx.execute('UPDATE bond_static SET val_yield=NULL WHERE windcode=?',(backend.FLOOR_CODE,))
    case.feed(8.1,8.2)
    with case.login('a') as (_,client):
        bridge(page,client);page.goto(url+'/#/quote')
        row=page.locator('.mkt-row',has_text='本人通用底价合成券')
        expect(row).to_have_count(1)
        expect(row.locator('td').nth(4)).to_have_text('估值+7.0BP（待估值）')
        expect(row.locator('td').nth(5)).to_have_text('估值−7.0BP（待估值）')

"""Real Vue + isolated real HTTP/SQLite; synthetic rows, never live services."""
import importlib.util
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

spec = importlib.util.spec_from_file_location('public_unbound_api_fixture', Path(__file__).resolve().parents[3] / 'tests/acceptance/test_public_quote_unbound_20261105.py')
backend = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backend)
public_desk = backend.public_desk

OPTIONAL = set(backend.OPTIONAL)


def bridge(page, client):
    observed = []
    paths = OPTIONAL | {'/api/auth/me','/api/bonds','/api/bonds/resolve','/api/bond/000100.IB','/api/monitor/counterparties'}
    if client.get('/api/auth/me').json()['data']['account_uid']:
        paths.add('/api/im/links')
    def route(r):
        request = r.request
        parsed = urlsplit(request.url)
        if parsed.path not in paths:
            r.fallback(); return
        target = parsed.path + ('?' + parsed.query if parsed.query else '')
        response = client.request(request.method, target, content=request.post_data,
            headers={'content-type':'application/json'} if request.post_data else {})
        observed.append((request.method,parsed.path,response.status_code))
        r.fulfill(status=response.status_code, content_type=response.headers.get('content-type','application/json'), body=response.content)
    page.route('**/api/**', route)
    return observed


def open_detail(page):
    page.locator('.mkt-row').get_by_text('独立公共行情合成券', exact=True).click()
    expect(page.locator('.bond-mdl')).to_be_visible()


def test_unbound_initial_and_periodic_market_reads_do_not_poll_private_state_or_toast(ui,public_desk):
    page,url,*_=ui;app,client=public_desk
    page.clock.install()
    page.add_init_script("""window.__testIntervals = []; const original = window.setInterval, originalTimeout = window.setTimeout;
      window.setInterval = (...args) => { window.__testIntervals.push(args[1]); return original(...args); };
      window.setTimeout = (...args) => { window.__testIntervals.push(args[1]); return originalTimeout(...args); };
      window.__privateErrors = []; addEventListener('DOMContentLoaded', () => {
        new MutationObserver(() => document.querySelectorAll('.ant-message-error').forEach(n => {
          if (!window.__privateErrors.includes(n.textContent)) window.__privateErrors.push(n.textContent);
        })).observe(document.body, {childList:true,subtree:true});
      });""")
    observed=bridge(page,client)
    page.goto(url+'/#/quote')
    expect(page.locator('.mkt-row')).to_have_count(1)
    # Observe completed public heartbeats, not a blind sleep. Each interval is 3 s.
    page.wait_for_function('window.__testIntervals.includes(3000)')
    def public_head(response):
        parsed = urlsplit(response.url)
        return (response.request.method == 'GET' and parsed.path == '/api/bonds'
                and parse_qs(parsed.query).get('before') == ['0'] and response.status == 200)

    for _ in range(3):
        with page.expect_response(public_head) as response:
            page.clock.run_for(3100)
        assert response.value.status==200
    assert page.evaluate('window.__privateErrors')==[]
    private=[entry for entry in observed if entry[1] in OPTIONAL]
    assert all(status==200 for _,_,status in private), private
    assert all(sum(path==target for _,path,_ in private)<=1 for target in OPTIONAL), private
    expect(page.locator('.ant-message-notice-error')).to_have_count(0)
    assert app.state.repository.binding_for(backend.OWNER) is None


def test_unbound_real_public_detail_is_visible_despite_private_forbidden(ui,public_desk):
    page,url,*_=ui;_,client=public_desk;observed=bridge(page,client)
    assert client.get('/api/monitor/counterparties').status_code==403
    page.goto(url+'/#/quote');open_detail(page)
    modal=page.locator('.bond-mdl')
    expect(modal.get_by_text('当前市场最优报价',exact=True)).to_be_visible()
    expect(modal.locator('.best-card.bid')).to_contain_text('2.15')
    expect(modal).to_contain_text('绑定')
    expect(page.locator('.ant-message-notice-error')).to_have_count(0)
    assert ('GET','/api/bond/000100.IB',200) in observed


def test_bound_private_500_is_local_error_and_never_a_false_empty_counterparty_result(ui,public_desk,monkeypatch):
    page,url,*_=ui;app,client=public_desk
    app.state.repository.bind_account(backend.OWNER,'synthetic-account','synthetic-workbench')
    def fail(*args,**kwargs):raise RuntimeError('SYNTHETIC_COUNTERPARTY_FAILURE')
    monkeypatch.setattr(app.state.repository,'snapshot',fail)
    observed=bridge(page,client)
    page.goto(url+'/#/quote');open_detail(page)
    modal=page.locator('.bond-mdl')
    expect(modal.get_by_text('当前市场最优报价',exact=True)).to_be_visible()
    expect(modal.locator('.best-card.bid')).to_contain_text('2.15')
    # The private region must disclose a failure, not imply "no counterparties".
    expect(modal).to_contain_text(__import__('re').compile('失败|错误|异常|HTTP 500'))
    assert ('GET','/api/monitor/counterparties',500) in observed
    expect(modal.get_by_test_id('bond-configure-rfq')).to_have_count(0)


def test_public_detail_500_still_reports_an_error(ui,public_desk):
    page,url,*_=ui;app,client=public_desk;bridge(page,client)
    def fail(code):raise RuntimeError('SYNTHETIC_PUBLIC_FAILURE')
    app.state.market.detail_provider=fail
    page.goto(url+'/#/quote');open_detail(page)
    expect(page.locator('.bond-mdl')).to_contain_text(__import__('re').compile('失败|错误|异常|HTTP 500'))
    expect(page.locator('.bond-mdl .best-card')).to_have_count(0)


def test_public_market_no_longer_claims_fixed_members_or_new_quote_identities(ui):
    page,url,*_=ui
    page.goto(url+'/#/quote')
    expect(page.locator('.mkt-row')).to_have_count(1)
    expect(page.get_by_text('分页成员与总数为固定快照',exact=False)).to_have_count(0)
    expect(page.get_by_text('新的报价身份',exact=False)).to_have_count(0)


def test_unbound_personal_strategy_operation_guides_binding_without_write(ui,public_desk):
    page,url,_,requests,_=ui;_,client=public_desk;observed=bridge(page,client)
    page.goto(url+'/#/quote')
    expect(page.locator('.mkt-row')).to_have_count(1)
    page.get_by_role('button',name='询价策略',exact=True).click()
    expect(page.locator('.ant-message-notice')).to_contain_text('绑定')
    expect(page.locator('.strategy-mdl')).to_have_count(0)
    assert not any(method=='POST' and path in OPTIONAL for method,path,_ in observed)
    assert not any(request.method=='POST' and any(key in request.url for key in ('send','preview','/strategy','/floor')) for request in requests)


def test_late_counterparties_cannot_reopen_or_populate_detail_after_unbinding(ui,public_desk):
    page,url,*_=ui;app,client=public_desk
    app.state.repository.bind_account(backend.OWNER,'synthetic-account','synthetic-workbench')
    bridge(page,client)
    held=[]
    page.route('**/api/monitor/counterparties',lambda route:held.append(route))
    page.goto(url+'/#/quote')
    with page.expect_request('**/api/monitor/counterparties'):
        open_detail(page)
    expect(page.locator('.bond-mdl .best-card.bid')).to_contain_text('2.15')
    # Explicit client identity transition while a genuine browser request is pending.
    page.evaluate("async () => { const m=await import('/src/lib/imLink.ts'); m.clearImState(); }")
    expect(page.locator('.bond-mdl')).to_have_count(0)
    assert len(held)==1
    held[0].fulfill(status=200,json={'ok':True,'data':[{'id':'old-peer','name':'迟到旧账号对手','bonds':[{'code':'000100.IB','stage':'询价中'}]}]})
    open_detail(page)
    expect(page.locator('.bond-mdl .best-card.bid')).to_contain_text('2.15')
    expect(page.locator('.bond-mdl')).to_contain_text('绑定')
    expect(page.get_by_text('迟到旧账号对手',exact=False)).to_have_count(0)
    assert len(held)==1

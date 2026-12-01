import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from playwright.sync_api import expect
import importlib.util
ROOT=Path(__file__).resolve().parents[2]
_spec=importlib.util.spec_from_file_location('remediation_existing_ui',ROOT/'web/tests/acceptance/conftest.py')
_fixtures=importlib.util.module_from_spec(_spec);_spec.loader.exec_module(_fixtures)
frontend_url=_fixtures.frontend_url
browser=_fixtures.browser
ui=_fixtures.ui

def fulfill(route, data):route.fulfill(status=200,content_type='application/json',body=json.dumps(data))
def test_empty_market_discovers_new_bond_from_real_websocket(ui):
    page,url,*_=ui
    page.clock.install()
    state={'rows':[],'list_calls':0,'resolve_calls':0,'sockets':[]}
    page.add_init_script('window.SharedWorker=undefined;window.Worker=undefined;')
    def get(route):
        state['list_calls']+=1
        fulfill(route,{'ok':True,'data':state['rows'],'total':len(state['rows']),'hasMore':False,'source':'public'})
    def resolve(route):
        state['resolve_calls']+=1
        fulfill(route,{'ok':True,'data':state['rows']})
    def socket(ws):
        state['sockets'].append(ws)
        def receive(raw):
            m=json.loads(raw)
            if m['op']=='auth':
                ws.send(json.dumps({'op':'auth','ok':True}))
                page.evaluate('window.__remediationQuoteAuthenticated = true')
            elif m['op']=='ping':ws.send(json.dumps({'op':'pong'}))
        ws.on_message(receive)
    page.route('**/api/bonds?*',get);page.route('**/api/bonds/resolve',resolve)
    page.route_web_socket('**/ws/quote',socket)
    page.goto(url+'/#/quote')
    page.wait_for_function('window.__remediationQuoteAuthenticated === true')
    assert state['sockets']
    before=state['list_calls']
    state['rows']=[{'code':'NEW.IB','name':'新入合成券','bondUniCode':'new-uni','status':'待询价','ob':3.33,'tags':[]}]
    state['sockets'][0].send(json.dumps({'op':'batch','group':'bond-all','items':[{'u':'new-uni','f':100,'t':1800000000000,'bb':3.33}]}))
    page.clock.run_for(12000)
    expect(page.locator('.mkt-row')).to_contain_text('新入合成券')
    assert state['list_calls']>before

def test_slow_rest_preserves_newer_real_websocket_quote(ui):
    page,url,*_=ui
    page.clock.install()
    page.add_init_script('window.SharedWorker=undefined;window.Worker=undefined;')
    row={'code':'SYNTH.IB','name':'时序合成券','bondUniCode':'uni-test','flowId':10,'status':'待询价','ob':2.0,'oo':2.1,'tags':[]}
    held=[];subscribed=[]
    park=False
    def get(route):
        assert parse_qs(urlsplit(route.request.url).query)['before'] == ['0']
        if park:
            held.append(route)
        else:
            fulfill(route,{'ok':True,'data':[row],'total':1,'hasMore':False,'source':'public'})
    page.route('**/api/bonds?*',get)
    def socket(ws):
        def received(raw):
            msg=json.loads(raw)
            if msg['op']=='auth':
                ws.send(json.dumps({'op':'auth','ok':True}))
            elif msg['op']=='sub' and 'bond-all' in msg['groups']:
                subscribed.append(ws)
        ws.on_message(received)
    page.route_web_socket('**/ws/quote',socket)
    page.goto(url+'/#/quote')
    page.clock.run_for(1600)
    expect(page.locator('.mkt-row')).to_contain_text('2.0000')
    park=True
    # Live push keeps REST as a 15 s fallback poll.
    page.clock.run_for(16000)
    assert len(held)==1 and subscribed
    subscribed[-1].send(json.dumps({'op':'batch','group':'bond-all','items':[{'u':'uni-test','f':30,'t':1000,'bb':3.3}]}))
    page.clock.run_for(600)
    expect(page.locator('.mkt-row')).to_contain_text('3.3000')
    with page.expect_response(lambda r: r.request.method=='GET' and urlsplit(r.url).path=='/api/bonds'
                              and parse_qs(urlsplit(r.url).query).get('before')==['0']) as completed:
        fulfill(held.pop(0),{'ok':True,'data':[{**row,'flowId':20,'ob':2.2}],'total':1,'hasMore':False,'source':'public'})
    assert completed.value.status==200
    page.clock.run_for(100)
    expect(page.locator('.mkt-row')).to_contain_text('3.3000')
    expect(page.locator('.mkt-row')).not_to_contain_text('2.2000')



def test_binding_switch_closes_detail_and_removes_previous_private_projection(ui):
    page,url,state,*_=ui
    state['rfq_enabled']=True  # auth/me and im/links describe the same bound synthetic account.
    page.clock.install()
    row={'code':'000100.IB','name':'账号隔离合成券','bondUniCode':'same-bond','status':'待询价','ob':2,'oo':2.1,'tags':[]}
    current={'old':True}
    page.route('**/api/bonds?*',lambda r:fulfill(r,{'ok':True,'data':[row],'total':1,'hasMore':False,'source':'public'}))
    page.route('**/api/bonds/resolve',lambda r:fulfill(r,{'ok':True,'data':[row]}))
    page.route('**/api/im/inquiry/floor',lambda r:fulfill(r,{'ok':True,'data':{'items':[
        {'code':row['code'],'kind':'yield','value':9.99,'revision':1}] if current['old'] else []}}))
    page.route('**/api/im/rfq/status',lambda r:fulfill(r,{'ok':True,'data':{'items':[
        {'code':row['code'],'status':'已报价'}] if current['old'] else []}}))
    state['bond_detail']={'bond':{**row,'ib':9.99,'has_active_intent':True},'instructions':[]}
    page.goto(url+'/#/quote');page.clock.run_for(1600)
    expect(page.locator('.mkt-row')).to_contain_text('9.99')
    expect(page.locator('.mkt-row')).to_contain_text('已报价')
    page.locator('.mkt-row .name').click()
    expect(page.locator('.bond-mdl .side-card.bid')).to_contain_text('9.9900')
    current['old']=False
    page.evaluate('''async () => {const m=await import('/src/lib/imLink.ts');m.clearImState();m.setImBinding({workbench_id:'synthetic-wb-B',version:2,context_id:'synthetic-context-B'},'synthetic-B')}''')
    expect(page.locator('.bond-mdl')).not_to_be_visible()
    page.clock.run_for(1000)
    expect(page.locator('.mkt-row')).to_contain_text('账号隔离合成券')
    expect(page.locator('.mkt-row')).not_to_contain_text('9.99')
    expect(page.locator('.mkt-row')).not_to_contain_text('已报价')

"""DPR06 real browser: current-page refresh switches private mode both ways."""
import json

from playwright.sync_api import expect


def test_current_page_qt_enable_and_disable_fences_public_websocket(ui):
    page, url, *_ = ui
    page.clock.install()
    page.add_init_script('window.SharedWorker=undefined;window.Worker=undefined;')
    row = {'code': 'DPR.IB', 'name': '动态行情合成券', 'bondUniCode': 'dpr-uni', 'flowId': 10,
           'status': '待询价', 'ob': 2.0, 'oo': 2.1, 'tags': [], 'obs': 'public'}
    state = {'private': False, 'revision': 'initial', 'resolve_calls': 0}
    sockets = []
    def fulfill(route, data):
        route.fulfill(status=200, content_type='application/json', body=json.dumps(data))
    page.route('**/api/bonds?*', lambda route: fulfill(route, {
        'ok': True, 'data': [row], 'total': 1, 'hasMore': False,
        'privateCombined': False, 'quoteConfigRevision': 'initial'}))
    def resolve(route):
        state['resolve_calls'] += 1
        fulfill(route, {'ok': True, 'data': [{**row, 'ob': 1.8 if state['private'] else 2.2,
                      'obs': 'QT' if state['private'] else 'public'}],
                       'privateCombined': state['private'], 'quoteConfigRevision': state['revision']})
    page.route('**/api/bonds/resolve', resolve)
    def socket(ws):
        sockets.append(ws)
        def receive(raw):
            value = json.loads(raw)
            if value['op'] == 'auth': ws.send(json.dumps({'op': 'auth', 'ok': True}))
            elif value['op'] == 'ping': ws.send(json.dumps({'op': 'pong'}))
        ws.on_message(receive)
    page.route_web_socket('**/ws/quote', socket)
    page.goto(url + '/#/quote')
    expect(page.locator('.mkt-row')).to_contain_text(row['name'])
    page.clock.run_for(4000)
    expect(page.locator('.mkt-row')).to_contain_text('2.2000')
    assert sockets
    state.update(private=True, revision='enabled')
    page.clock.run_for(12000)
    expect(page.locator('.mkt-row')).to_contain_text('1.8000')
    sockets[0].send(json.dumps({'op': 'batch', 'group': 'bond-all',
        'items': [{'u': 'dpr-uni', 'f': 101, 't': 1800000000000, 'bb': 2.5}]}))
    page.clock.run_for(600)
    expect(page.locator('.mkt-row')).to_contain_text('1.8000')
    state.update(private=False, revision='disabled')
    page.clock.run_for(12000)
    expect(page.locator('.mkt-row')).to_contain_text('2.2000')
    sockets[0].send(json.dumps({'op': 'batch', 'group': 'bond-all',
        'items': [{'u': 'dpr-uni', 'f': 102, 't': 1800000000001, 'bb': 2.6}]}))
    page.clock.run_for(600)
    expect(page.locator('.mkt-row')).to_contain_text('2.6000')

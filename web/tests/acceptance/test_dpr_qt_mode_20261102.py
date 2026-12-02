"""DPR06 real browser: current-page refresh switches private mode both ways."""
import json
import time

from playwright.sync_api import expect


def test_current_page_qt_enable_and_disable_fences_public_websocket(ui, record_property):
    page, url, *_ = ui
    page.clock.install()
    page.add_init_script('window.SharedWorker=undefined;window.Worker=undefined;')
    row = {'code': 'DPR.IB', 'name': '动态行情合成券', 'bondUniCode': 'dpr-uni', 'flowId': 10,
           'status': '待询价', 'ob': 2.0, 'oo': 2.1, 'tags': [], 'obs': 'public'}
    state = {'private': False, 'revision': 'initial', 'bid': row['ob'], 'resolve_calls': 0}
    sockets = []
    subscribed = []
    def fulfill(route, data):
        route.fulfill(status=200, content_type='application/json', body=json.dumps(data))
    def projection():
        return {'source':'public_with_private_qt' if state['private'] else 'public','data': [{**row, 'ob': state['bid'], 'obs': 'QT' if state['private'] else 'public'}],
                'total': 1, 'privateCombined': state['private'], 'quoteConfigRevision': state['revision']}

    def market_page(route):
        fulfill(route, {'ok': True, **projection(), 'hasMore': False,
                        'nextBefore': row['flowId'], 'nextUni': row['bondUniCode']})

    def resolve(route):
        state['resolve_calls'] += 1
        fulfill(route, {'ok': True, **projection()})

    page.route('**/api/bonds?*', market_page)
    page.route('**/api/bonds/resolve', resolve)
    def socket(ws):
        sockets.append(ws)
        def receive(raw):
            value = json.loads(raw)
            if value['op'] == 'auth': ws.send(json.dumps({'op': 'auth', 'ok': True}))
            elif value['op'] == 'sub' and 'bond-all' in value['groups']:
                subscribed.append(ws)
            elif value['op'] == 'ping': ws.send(json.dumps({'op': 'pong'}))
        ws.on_message(receive)
    def wait_for_subscription(*previous):
        # 页面报价先由 HTTP 更新，浏览器随后才能完成新连接的认证和订阅。
        deadline = time.monotonic() + 5
        while not subscribed or subscribed[-1] in previous:
            if time.monotonic() >= deadline:
                raise AssertionError("行情连接未在 5 秒内完成新的订阅")
            page.wait_for_timeout(20)

    page.route_web_socket('**/ws/quote', socket)
    page.goto(url + '/#/quote')
    expect(page.locator('.mkt-row')).to_contain_text(row['name'])
    expect(page.locator('.mkt-row')).to_contain_text('2.0000')
    state.update(bid=2.2)
    # Live public push keeps REST as a 15 s fallback poll.
    page.clock.run_for(16000)
    expect(page.locator('.mkt-row')).to_contain_text('2.2000')
    wait_for_subscription()
    assert subscribed
    original = subscribed[-1]
    state.update(private=True, revision='enabled', bid=1.8)
    page.clock.run_for(16000)
    expect(page.locator('.mkt-row')).to_contain_text('1.8000')
    def delta(ws, flow, bid):
        ws.send(json.dumps({'op': 'batch', 'group': 'bond-all',
            'items': [{'u': 'dpr-uni', 'f': flow, 't': 1800000000000 + flow, 'bb': bid}]}))

    wait_for_subscription(original)
    private_feed = subscribed[-1]
    assert private_feed != original
    delta(original, 101, 2.5)
    delta(private_feed, 102, 2.7)
    page.clock.run_for(600)
    expect(page.locator('.mkt-row')).to_contain_text('1.8000')
    state.update(private=False, revision='disabled', bid=2.2)
    page.clock.run_for(12000)
    expect(page.locator('.mkt-row')).to_contain_text('2.2000')
    delta(original, 103, 2.9)
    page.clock.run_for(600)
    expect(page.locator('.mkt-row')).to_contain_text('2.2000')
    wait_for_subscription(original, private_feed)
    assert subscribed[-1] != original
    current = subscribed[-1]
    record_property('subscribed_connections_initial_private_public',
                    ','.join(str(sockets.index(ws) + 1) for ws in (original, private_feed, current)))
    delta(current, 104, 2.6)
    page.clock.run_for(600)
    expect(page.locator('.mkt-row')).to_contain_text('2.6000')

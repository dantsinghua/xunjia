"""Independent paging/filter acceptance over the real Vue page and transport.

Only intercepted synthetic HTTP/WS peers; no live market, database or sending.
"""
from copy import deepcopy
from io import BytesIO
import json
from urllib.parse import parse_qs, urlsplit

import pytest
from openpyxl import Workbook, load_workbook
from playwright.sync_api import expect


class Market:
    def __init__(self, page):
        self.page = page
        self.gets = []
        self.resolves = []
        self.version = 10000
        self.park_head = False
        self.pending_heads = []
        self.sockets = []
        self.rows = [dict(code=f'{i+1:06d}.IB', name=f'合成分页-{i:03d}', bondUniCode=str(i+1),
            flowId=10000-i, issueTime=1800000000000, ob=2.1, oo=2.2, obv=1000, oov=2000,
            obs='合成经纪商', oos='合成经纪商', status='待询价', term='2Y',
            bondType='中票', clearing='+1', firmness='实盘', tags=['绿', '科创'],
            val_yield=2.15, net_price=100, issuer='合成发行人') for i in range(150)]
        # Exercise the supported main-thread transport with a real browser socket.
        page.add_init_script('window.SharedWorker = undefined; window.Worker = undefined;')
        page.route('**/api/bonds?*', self.get)
        page.route('**/api/bonds/resolve', self.resolve)
        page.route_web_socket('**/ws/quote', self.socket)

    @staticmethod
    def fulfill(route, data):
        route.fulfill(status=200, content_type='application/json', body=json.dumps(data, ensure_ascii=False))

    def get(self, route):
        query = parse_qs(urlsplit(route.request.url).query)
        before = int(query.get('before', ['0'])[0])
        uni = query.get('beforeUni', ['0'])[0]
        self.gets.append({'before': before, 'uni': uni, 'filter': json.loads(query['filter'][0])})
        key = lambda row: (row['flowId'], row['bondUniCode'])
        ordered = sorted(self.rows, key=key, reverse=True)
        candidates = [r for r in ordered if not before or key(r) < (before, uni)]
        rows = candidates[:int(query.get('limit', ['50'])[0])]
        response = dict(ok=True, data=deepcopy(rows), total=len(ordered), hasMore=len(candidates) > len(rows),
                        nextBefore=rows[-1]['flowId'] if rows else 0,
                        nextUni=rows[-1]['bondUniCode'] if rows else '0', source='public')
        if self.park_head and not before:
            self.pending_heads.append((route, response))
        else:
            self.fulfill(route, response)

    def resolve(self, route):
        codes = route.request.post_data_json['selection'].get('windcodes', [])
        self.resolves.append(codes)
        self.fulfill(route, {'ok': True, 'data': [r for r in self.rows if r['code'] in codes]})

    def socket(self, websocket):
        self.sockets.append(websocket)
        def received(raw):
            message = json.loads(raw)
            if message.get('op') == 'auth':websocket.send(json.dumps({'op': 'auth', 'ok': True}))
            elif message.get('op') == 'ping':websocket.send(json.dumps({'op': 'pong'}))
        websocket.on_message(received)

    def burst(self, iteration):
        assert self.sockets, 'The real quote transport did not connect to its isolated WS peer'
        items = [dict(u=str(i+1), f=2000000+iteration*50+i, t=1800000000000,
                      bb=4.2222, bo=4.3333) for i in range(20)]
        items.extend(dict(u=str(1000+i), f=3000000+iteration*50+i, t=1800000000000, bb=8.8888)
                     for i in range(20))
        for websocket in self.sockets:
            websocket.send(json.dumps({'op': 'batch', 'group': 'bond-all', 'sendTime': 1800000000000, 'items': items}))


    def publish(self, index, price):
        if index == len(self.rows):
            self.rows.append(dict(self.rows[0], code=f'{index+1:06d}.IB',
                                  bondUniCode=str(index+1), name=f'合成分页-{index:03d}'))
        row = self.rows[index]
        self.version += 1
        row.update(flowId=self.version, issueTime=1800000000000+self.version, ob=price)
        message = {'op': 'batch', 'group': 'bond-all', 'sendTime': row['issueTime'],
                   'items': [dict(u=row['bondUniCode'], f=self.version, t=row['issueTime'], bb=price)]}
        for ws in self.sockets:
            ws.send(json.dumps(message))

    def history(self):
        return [(r['before'], r['uni']) for r in self.gets if r['before']]


def open_market(page, url, market):
    page.goto(url+'/#/quote')
    # Auth/binding initialization can invalidate the first in-flight read;
    # allow its debounced retry before measuring navigation traffic.
    page.clock.run_for(1600)
    expect(page.locator('.mkt-row .name').first).to_have_text('合成分页-000')
    assert market.gets and all(item['before'] == 0 for item in market.gets)
    market.gets.clear()


def tick(page):
    page.clock.run_for(3500)


def scroll(scroller, position):
    scroller.evaluate("""(el, pos) => {
        el.scrollTop = pos === 'bottom' ? el.scrollHeight : pos;
        el.dispatchEvent(new Event('scroll'));
    }""", position)


def visible_anchor(scroller):
    name, offset, height = scroller.evaluate("""el => {
        const viewport = el.getBoundingClientRect();
        const header = el.querySelector('th.subcol').getBoundingClientRect();
        if (header.bottom <= viewport.top || header.bottom >= viewport.bottom)
            throw new Error('Sticky header outside viewport');
        const row = [...el.querySelectorAll('.mkt-row')].find(r => {
            const box = r.getBoundingClientRect();
            return box.bottom > header.bottom && box.top < viewport.bottom;
        });
        if (!row) throw new Error('No visible quote row below sticky header');
        const box = row.getBoundingClientRect();
        return [row.querySelector('.name').textContent, box.top-header.bottom, box.height];
    }""")
    assert -height < offset <= 1, (name, offset, height)
    return name, offset


def assert_anchor(scroller, expected):
    name, offset = visible_anchor(scroller)
    assert name == expected[0]
    assert abs(offset-expected[1]) <= 1, (name, expected[1], offset)
    return offset


def test_live_top_orders_old_and_new_quotes_and_keeps_selection(ui):
    page, url, *_ = ui
    page.clock.install()
    market = Market(page)
    open_market(page, url, market)
    names = page.locator('.mkt-row .name')
    chosen = page.locator('.mkt-row').filter(has_text='合成分页-004')
    chosen.get_by_role('checkbox').check()
    market.publish(4, 4.2222)
    page.clock.run_for(600)
    expect(names.first).to_have_text('合成分页-004')
    expect(chosen).to_contain_text('4.2222')
    expect(chosen.get_by_role('checkbox')).to_be_checked()
    # Observe actual CSS feedback on the updated quote, not just a data mutation.
    assert chosen.locator('td').evaluate_all("""cells => cells.some(td =>
        getComputedStyle(td,'::after').animationName !== 'none' ||
        td.getAnimations({subtree:true}).length > 0)""")
    market.publish(150, 5.5555)
    tick(page)
    expect(names.nth(0)).to_have_text('合成分页-150')
    expect(names.nth(1)).to_have_text('合成分页-004')
    expect(chosen.get_by_role('checkbox')).to_be_checked()
    assert not market.history()


@pytest.mark.parametrize('return_path', ['button', 'scroll'])
def test_append_history_preserves_viewport_cursor_and_resumes_live_top(ui, return_path, record_property):
    page, url, *_ = ui
    page.clock.install()
    market = Market(page)
    open_market(page, url, market)
    scroller = page.locator('.table-scroll')
    back = page.get_by_test_id('quote-return-latest')
    scroll(scroller, 'bottom')
    tick(page)
    assert market.history() == [(9951, '50')]
    assert scroller.evaluate('el => el.scrollTop') > 0
    # Stand at a fractional-row offset inside the appended page.
    scroll(scroller, 2507)
    page.clock.run_for(100)
    old_name, old_offset = visible_anchor(scroller)
    selected = page.locator('.mkt-row').filter(has=page.get_by_text(old_name, exact=True))
    # Pick a fully visible row below the anchor: Playwright need not scroll a
    # partially occluded checkbox out from under the sticky header.
    selected = selected.locator('xpath=following-sibling::tr[contains(@class,"mkt-row")][1]')
    selected_name = selected.locator('.name').inner_text()
    selected = page.locator('.mkt-row').filter(has=page.get_by_text(selected_name, exact=True))
    selected.get_by_role('checkbox').check()
    checked_offset = assert_anchor(scroller, (old_name, old_offset))
    initial_height = scroller.evaluate('el => el.scrollHeight')
    market.publish(150, 5.5555)
    tick(page)
    assert scroller.evaluate('el => el.scrollHeight') > initial_height
    merged_offset = assert_anchor(scroller, (old_name, old_offset))
    record_property("anchor_before_check_after_check_after_insert",
                    f"{old_name}: {old_offset}, {checked_offset}, {merged_offset}")
    expect(selected.get_by_role('checkbox')).to_be_checked()
    # A single head insertion can require a catch-up read at the shifted head
    # tail (9952,49). Only explicit bottom gestures advance the history cursor.
    assert all(key == (9952, '49') for key in market.history()[1:])
    before_next_scroll = len(market.history())
    scroll(scroller, 'bottom')
    tick(page)
    assert market.history()[before_next_scroll:] == [(9901, '100')]
    # Read through virtualized windows without touching the live-top trigger.
    seen = {}
    for pos in range(220, scroller.evaluate('el => el.scrollHeight'), 360):
        scroll(scroller, pos)
        page.clock.run_for(40)
        for label, y in scroller.evaluate("""el => [...el.querySelectorAll('.mkt-row')].map(r =>
            [r.querySelector('.name').textContent, Math.round(r.getBoundingClientRect().top + el.scrollTop)])"""):
            assert label not in seen or abs(seen[label]-y) <= 1, f'Duplicate listing: {label}'
            seen[label] = y
    assert set(seen) == {r['name'] for r in market.rows}
    assert market.history()[before_next_scroll:] == [(9901, '100')]
    if return_path == 'button':
        page.get_by_test_id('quote-return-latest').click()
    else:
        scroll(scroller, 0)
    tick(page)
    assert scroller.evaluate('el => el.scrollTop') == 0
    expect(back).to_be_hidden()
    market.publish(8, 6.6666)
    tick(page)
    expect(page.locator('.mkt-row .name').first).to_have_text('合成分页-008')


def test_return_top_control_is_visible_only_while_browsing_below_top(ui):
    page, url, *_ = ui
    page.clock.install()
    market = Market(page)
    open_market(page, url, market)
    back = page.get_by_role('button', name='返回顶部', exact=True)
    expect(back).to_be_hidden()
    scroller = page.locator('.table-scroll')
    scroll(scroller, 650)
    expect(back).to_be_visible()
    scroll(scroller, 'bottom')
    tick(page)
    assert market.history() == [(9951, '50')]
    expect(back).to_be_visible()
    back.click()
    expect(back).to_be_hidden()
    assert scroller.evaluate('el => el.scrollTop') == 0


def test_multi_page_burst_and_tied_flow_use_separate_live_and_history_cursors(ui):
    page, url, *_ = ui
    page.clock.install()
    market = Market(page)
    # The 50th and 51st rows straddle one flow; descending string keys 51, 50.
    market.rows[50]["flowId"] = market.rows[49]["flowId"]
    open_market(page, url, market)
    scroller = page.locator(".table-scroll")
    scroll(scroller, "bottom")
    tick(page)
    first_tail = (9951, "51")
    next_tail = (9901, "100")
    assert market.history() == [first_tail]
    scroll(scroller, 2481)
    page.clock.run_for(100)
    old_name, old_offset = visible_anchor(scroller)

    # One transport batch contains 55 old rows and 65 new ones. All share
    # the same flow, including across the 50-row REST page boundary.
    revision = 22000
    changed = []
    for index in [*range(55), *range(150, 215)]:
        if index >= 150:
            market.rows.append(dict(market.rows[0], code=f"{index+1:06d}.IB",
                                    bondUniCode=str(index+1), name=f"合成分页-{index:03d}"))
        row = market.rows[index]
        row.update(flowId=revision, issueTime=1800000022000, ob=4.5678)
        changed.append(dict(u=row["bondUniCode"], f=revision, t=row["issueTime"], bb=row["ob"]))
    assert market.sockets
    for ws in market.sockets:
        ws.send(json.dumps({"op": "batch", "group": "bond-all", "sendTime": 1800000022000,
                            "items": changed}))
    # Allow bounded catch-up across several read cycles without a bottom gesture.
    for _ in range(5):
        tick(page)
    assert_anchor(scroller, (old_name, old_offset))
    ordered = sorted((r['bondUniCode'] for r in market.rows if r['flowId'] == revision), reverse=True)
    completions = [key for key in market.history() if key[0] == revision]
    assert completions[:2] == [(revision, ordered[49]), (revision, ordered[99])]
    assert [key for key in market.history() if key[0] < revision] == [first_tail]

    # Traverse only the loaded range: leave a viewport margin at the bottom.
    found = {}
    height = scroller.evaluate("el => el.scrollHeight-el.clientHeight")
    for pos in range(220, height-60, 320):
        scroll(scroller, pos)
        page.clock.run_for(30)
        for label, price, y in scroller.evaluate("""el => [...el.querySelectorAll('.mkt-row')].map(r =>
            [r.querySelector('.name').textContent, r.textContent.includes('4.5678'),
             Math.round(r.getBoundingClientRect().top + el.scrollTop)])"""):
            assert label not in found or found[label] == (price, y)
            found[label] = (price, y)
    updated = [market.rows[i]["name"] for i in [*range(55), *range(150, 215)]]
    assert all(name in found and found[name][0] for name in updated)
    assert len({found[name][1] for name in updated}) == len(updated)
    scroll(scroller, "bottom")
    tick(page)
    assert [key for key in market.history() if key[0] < revision] == [first_tail, next_tail]


def test_slow_head_under_bursts_does_not_block_history(ui):
    page, url, *_ = ui
    page.clock.install()
    market = Market(page)
    open_market(page, url, market)
    market.park_head = True
    for iteration in range(30):
        market.burst(iteration)
        page.clock.run_for(100)
    assert market.pending_heads
    scroller = page.locator('.table-scroll')
    scroll(scroller, 'bottom')
    tick(page)
    assert market.history() == [(9951, '50')]
    scroll(scroller, 2507)
    page.clock.run_for(100)
    anchor = visible_anchor(scroller)
    for route, response in market.pending_heads:
        market.fulfill(route, response)
    market.park_head = False
    tick(page)
    assert visible_anchor(scroller) == anchor
    assert market.history() == [(9951, '50')]


def test_filter_change_invalidates_history_and_late_head(ui):
    page, url, *_ = ui
    page.clock.install()
    market = Market(page)
    open_market(page, url, market)
    scroller = page.locator('.table-scroll')
    scroll(scroller, 'bottom')
    tick(page)
    assert market.history() == [(9951, '50')]
    market.rows[0]['ob'] = 3.25
    market.park_head = True
    market.burst(1)
    tick(page)
    assert market.pending_heads
    old_requests = list(market.pending_heads)
    market.park_head = False
    market.rows[0]['ob'] = 2.1
    search = page.get_by_placeholder('债券代码 / 简称 / 发行人')
    search.fill('合成分页')
    search.press('Enter')
    expect(page.locator('.mkt-row').first).to_contain_text('2.1000')
    for route, response in old_requests:
        market.fulfill(route, response)
    page.clock.run_for(200)
    expect(page.locator('.mkt-row').first).not_to_contain_text('3.2500')
    scroll(scroller, 'bottom')
    tick(page)
    assert market.history() == [(9951, '50'), (9951, '50')]
    assert market.gets[-1]['filter']['keyword'] == '合成分页'


def test_hidden_unconnected_filters_preserve_supported_indices_and_export_scope(ui, tmp_path):
    page, url, state, requests, _ = ui
    page.clock.install(); market = Market(page)
    workbook = Workbook(); workbook.active.append(['code', 'source']); workbook.active.append(['000001.IB', 'synthetic-paging'])
    output = BytesIO(); workbook.save(output); state['export_bytes'] = output.getvalue()
    open_market(page, url, market)
    groups = page.locator('.f-group')
    expect(groups.locator('.f-label')).to_have_text(['当前状态', '报价类型', '清算', '标签', '类型', '期限'])
    for label in ('可部分执行', '意向价', '公募', '私募'):
        expect(page.locator('.filter').get_by_text(label, exact=True)).to_have_count(0)
    expect(page.get_by_role('button', name='保存筛选为方案组（未开放）', exact=True)).to_have_count(0)
    def group(title):return groups.filter(has=page.get_by_text(title, exact=True))
    expect(group('报价类型').locator('.chip')).to_have_text(['全部', '实盘'])
    expect(group('标签').locator('.chip')).to_have_text(['全部', '绿色债', '科创债'])
    expect(group('清算').locator('.chip')).to_have_text(['全部', '+0', '+1', '+N'])
    expect(group('类型').locator('.chip')).to_have_text(['全部信用', '国债', '政金债', '中票', '短融', 'PPN', '公司债', '企业债', 'ABS', '次级债'])
    expect(group('期限').locator('.chip')).to_have_text(['不限', '<1Y', '1–3Y', '3–5Y', '5–7Y', '7–10Y', '10Y+'])
    for title, label in [('当前状态', '待询价'), ('报价类型', '实盘'), ('清算', '+1'),
                         ('标签', '科创债'), ('类型', '中票'), ('期限', '1–3Y')]:
        group(title).get_by_text(label, exact=True).click()
    page.get_by_placeholder('债券代码 / 简称 / 发行人').fill('合成分页')
    page.locator('.price-grid input').nth(0).fill('2.0')
    page.locator('.price-grid input').nth(1).fill('2.3')
    page.get_by_role('button', name='筛选行情', exact=True).click()
    chosen = market.gets[-1]['filter']
    assert chosen['chips'] == {'当前状态': 1, '方案': 0, '报价类型': 1, '清算': 2, '标签': 2, '类型': 3, '期限': 2}
    assert chosen['keyword'] == '合成分页' and chosen['prices']['Bid'] == {'lo': '2.0', 'hi': '2.3'}
    assert set(chosen['groups']) == {'bond-type_中票', 'bond-tenor_1to3', 'bond-clearing_T1'}
    with page.expect_download() as pending:page.get_by_test_id('quote-export').click()
    downloaded = tmp_path/'paging-filter.xlsx'; pending.value.save_as(downloaded)
    assert load_workbook(downloaded, read_only=True).active['B2'].value == 'synthetic-paging'
    exported = json.loads(parse_qs(urlsplit(next(r.url for r in reversed(requests) if '/api/bonds/export?' in r.url)).query)['filter'][0])
    assert exported == chosen

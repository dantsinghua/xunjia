"""Follow a monitor bubble to the visible, per-step duration in Chromium."""
from playwright.sync_api import expect


def test_trace_dialog_distinguishes_elapsed_time_from_configured_wait(ui):
    page, origin, state, _, _ = ui
    state['chat_pages'] = {'': {'messages': [{'id': 'elapsed-case', 'role': 'peer', 'text': '查看合成耗时记录',
                                              'bond': '000100.IB', 'tag': '收到', 'time':'10:00:00'}],
                                'bonds': [], 'hasMore': False, 'nextCursor': None}}

    def stage(title, label, ms, cost):
        return {'title': title, 'desc': '已核对的合成证据', 'cost_label': label,
                'cost_ms': ms, 'cost': cost, 'reached': True, 'chips': []}

    record = {'id': 'elapsed-case', 'text': '查看合成耗时记录', 'status': '已持久化', 'summary': '合成链路',
              'dirLabel': '入站', 'meta': [], 'steps': [
                  stage('消息已落库', '原生至入库', 375, '375 毫秒'),
                  stage('分析记录', '建任务至提交', 1125, '1.125 秒'),
                  stage('发送回执', '领取至回执入账', 64250, '64.25 秒'),
                  stage('发送命令', '建单至领取', None, '未记录'), stage('决策记录', None, None, '未记录')]}
    page.route('**/api/negotiation/messages/elapsed-case/trace',
               lambda route: route.fulfill(json={'ok': True, 'data': record}))
    page.goto(origin + '/#/monitor')
    page.get_by_title('点击查看数据链路追踪').filter(has_text='查看合成耗时记录').click()
    cards = page.locator('.step-card')
    expect(cards).to_have_count(5)
    for card, (title, label, duration) in zip(cards.all(), [
        ('消息已落库', '原生至入库', '375 毫秒'), ('分析记录', '建任务至提交', '1.125 秒'),
        ('发送回执', '领取至回执入账', '64.25 秒'), ('发送命令', '建单至领取', '未记录'), ('决策记录', '', ''),
    ], strict=True):
        expect(card).to_contain_text(title)
        if label:
            expect(card.locator('.cost')).to_contain_text(label)
            expect(card.locator('.cost')).to_contain_text(duration)
        else:
            expect(card.locator('.cost')).to_have_count(0)
    expect(page.locator('.timeline')).not_to_contain_text('60 秒')

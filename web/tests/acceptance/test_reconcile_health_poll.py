"""Exercise the real monitor health timer without adjudicating or sending any actual command."""
from collections import Counter
from dataclasses import dataclass,field
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect


@dataclass
class Channel:
    uid: str = '910001'
    context: str = 'scope-a'
    cmd: str = 'qa-pending-a'
    proof: str = 'proof-hash-a'
    resolved: bool = False
    counts: Counter = field(default_factory=Counter)
    saves: list = field(default_factory=list)
    holds: list = field(default_factory=list)


@pytest.fixture
def review(ui,request):
    page, origin, _, _, _ = ui
    channel = Channel()
    def links(route):
        channel.counts['links'] += 1
        link = dict(id='qa-oss', name='合成通道', mode='oss', active=True, tested=True, account_uid=channel.uid,
                    workbench_id='qa-bench', context_id=channel.context, version=3, contacts=[],
                    account_nick='合成状态'+str(channel.counts['links']))
        route.fulfill(json={'ok':True, 'data':{'active_id':link['id'], 'links':[link]}})
    def unknown(route):
        channel.counts['unknown'] += 1
        item = dict(cmd_id=channel.cmd, account_uid=channel.uid, workbench_id='qa-bench', peer_id='qa-peer',
                    text='隔离核对样例', expected_result_hash=channel.proof, status='UNKNOWN', retired=False)
        route.fulfill(json={'ok':True,'data':[] if channel.resolved else [item]})
    def reconcile(route):
        assert route.request.method=='POST'
        channel.counts['save'] += 1
        channel.saves.append((urlsplit(route.request.url).path, route.request.post_data_json))
        channel.holds.append(route)
    page.route('**/api/im/links',links)
    page.route('**/api/im/commands/unknown',unknown)
    page.route('**/api/im/receipts/*/reconcile',reconcile)
    with page.expect_response(lambda r:r.url.endswith('/api/im/links')):
        page.goto(origin+'/#/monitor')
    page.get_by_role('button',name='核对未决指令').click()
    modal=page.get_by_role('dialog',name='核对发送结果未知的指令')
    modal.get_by_role('button').filter(has_text=channel.cmd).click()
    yield page,modal,channel
    request.node.user_properties.extend((key,channel.counts[key]) for key in ('links','unknown','save'))
    for route in channel.holds:
        route.abort()


def real_polls(page,count):
    for _ in range(count):
        with page.expect_response(lambda r:r.request.method=='GET' and r.url.endswith('/api/im/links'), timeout=12000) as event:
            pass
        event.value.finished()
        page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')


def set_draft(modal, result):
    form=modal.locator('form')
    form.get_by_role('combobox').select_option(result)
    if result=='sent':
        form.locator('input[name=native_id]').fill('synthetic-native-id')
    form.locator('textarea').fill('已核对隔离环境中的合成原始记录')
    form.get_by_role('checkbox').check()
    return form


def test_open_picker_selection_draft_and_focus_survive_same_binding_polls(review):
    page,modal,c=review
    form=set_draft(modal,'sent')
    evidence=form.locator('textarea')
    evidence.focus()
    real_polls(page,2)
    expect(evidence).to_be_focused()
    expect(evidence).to_have_value('已核对隔离环境中的合成原始记录')
    expect(form.locator('input[name=native_id]')).to_have_value('synthetic-native-id')
    expect(form.get_by_role('checkbox')).to_be_checked()
    picker=form.get_by_role('combobox')
    picker.click()
    assert picker.evaluate("el => el.matches(':open')")
    real_polls(page,1)
    assert picker.evaluate("el => el.matches(':open')")
    expect(picker).to_be_focused()
    page.keyboard.press('Escape')
    expect(picker).to_have_value('sent')
    expect(modal.locator('.chosen')).to_contain_text(c.cmd)
    assert c.counts['links']>=4 and c.counts['unknown']==1 and not c.saves


def test_health_refresh_does_not_release_or_repeat_inflight_save(review):
    page,modal,c=review
    form=set_draft(modal,'sent')
    form.get_by_role('button',name='保存人工核对结果').click()
    real_polls(page,2)
    expect(form.get_by_role('button',name='保存人工核对结果')).to_be_disabled()
    expect(modal.get_by_role('button',name='刷新核对证据')).to_be_disabled()
    assert c.counts['unknown']==1 and c.saves==[
        ('/api/im/receipts/'+c.cmd+'/reconcile',dict(status='sent',evidence='已核对隔离环境中的合成原始记录',
                                                     native_id='synthetic-native-id',expected_result_hash=c.proof,confirmed=True))]
    c.resolved=True
    c.holds.pop().fulfill(json={'ok':True,'data':{'state':'SENT','needs_review':False}})
    expect(modal.get_by_text('当前没有待核对指令。')).to_be_visible()
    assert c.counts['unknown']==2 and c.counts['save']==1


def test_conflict_requires_explicit_refresh_and_new_confirmation(review):
    page,modal,c=review
    form=set_draft(modal,'failed')
    with page.expect_request(lambda req:req.url.endswith('/reconcile')):
        form.get_by_role('button',name='保存人工核对结果').click()
    c.proof='proof-hash-b'
    c.holds.pop().fulfill(status=409,json={'ok':False,'detail':'隔离样例已被另一位维护人核对'})
    expect(form.get_by_role('alert')).to_be_visible()
    expect(form.get_by_role('checkbox')).not_to_be_checked()
    real_polls(page,1)
    assert c.counts['save']==1 and c.counts['unknown']==1
    modal.get_by_role('button',name='刷新核对证据').click()
    modal.get_by_role('button').filter(has_text=c.cmd).click()
    expect(form.get_by_role('combobox')).to_have_value('')
    expect(form.locator('textarea')).to_have_value('')
    expect(form.get_by_role('button',name='保存人工核对结果')).to_be_disabled()
    set_draft(modal,'cancelled')
    with page.expect_request(lambda req:req.url.endswith('/reconcile')):
        form.get_by_role('button',name='保存人工核对结果').click()
    assert [body['expected_result_hash'] for _,body in c.saves]==['proof-hash-a','proof-hash-b']
    c.resolved=True
    c.holds.pop().fulfill(json={'ok':True,'data':{'state':'CANCELLED','needs_review':False}})
    expect(modal.get_by_text('当前没有待核对指令。')).to_be_visible()


@pytest.mark.parametrize('change',['uid','context'])
def test_scope_change_retires_old_draft_and_late_save(review,change):
    page,modal,c=review
    form=set_draft(modal,'failed')
    old_cmd=c.cmd
    with page.expect_request(lambda req:req.url.endswith('/reconcile')):
        form.get_by_role('button',name='保存人工核对结果').click()
    if change=='uid':c.uid='920002'
    else:c.context='scope-b'
    c.cmd='qa-pending-b'
    c.proof='scope-b-proof'
    real_polls(page,1)
    next_item=modal.get_by_role('button').filter(has_text=c.cmd)
    expect(next_item).to_be_visible()
    expect(form).to_have_count(0)
    next_item.click()
    expect(form.locator('textarea')).to_have_value('')
    form.locator('textarea').fill('新范围的草稿')
    c.holds.pop().fulfill(json={'ok':True,'data':{'state':'FAILED','needs_review':False}})
    real_polls(page,1)
    expect(form.locator('textarea')).to_have_value('新范围的草稿')
    expect(modal.locator('.chosen')).to_contain_text(c.cmd)
    assert c.counts['save']==1 and c.saves[0][0].endswith('/'+old_cmd+'/reconcile')
    assert c.counts['unknown']==2


def test_manual_review_draft_and_monitor_channel_status_survive_health_polls(ui):
    page,origin,state,_,_=ui
    state['rfq_enabled']=True
    reads=Counter()
    def snapshot(route):
        reads['state']+=1
        row=dict(thread_id='qa-thread',peer_uid='qa-peer',analysis_dead_letter={
            'analysis_id':'qa-analysis','attempts':3,'failure':'合成解析诊断','from_revision':0,'through_revision':2})
        route.fulfill(json={'ok':True,'data':{'threads':[row], 'groups':[]}})
    def quarantine(route):
        reads['quarantine']+=1
        route.fulfill(json={'ok':True,'data':[]})
    page.route('**/api/negotiation/state',snapshot)
    page.route('**/api/negotiation/quarantine?*',quarantine)
    page.route('**/api/monitor/summary',lambda route:route.fulfill(json={'ok':True,'data':{
        'bot':{'status':'通道不可用','enabled':True},'sending':{'ready':False,'hint':'隔离采集端待确认'},'stats':[]}}))
    with page.expect_response(lambda r:r.url.endswith('/api/im/links')):
        page.goto(origin+'/#/monitor')
    status=page.locator('.bot-status')
    expect(status).to_contain_text('通道不可用')
    expect(status).to_have_attribute('title','隔离采集端待确认')
    expect(status.locator('.dot.pulse')).to_have_count(0)
    assert status.locator('.dot').evaluate('el => getComputedStyle(el).backgroundColor') != 'rgb(61, 166, 94)'
    expect(page.get_by_role('switch',name='机器人自动发送总开关')).to_have_attribute('aria-checked','true')
    page.get_by_test_id('manual-review-open').click()
    page.get_by_test_id('analysis-dead-letters').get_by_role('button').filter(has_text='qa-analysis').click()
    reason=page.get_by_test_id('analysis-skip-reason')
    reason.fill('隔离草稿，尚未执行跳过操作')
    before=reads.copy()
    real_polls(page,2)
    expect(reason).to_have_value('隔离草稿，尚未执行跳过操作')
    expect(reason).to_be_focused()
    assert before['state']>=1 and before['quarantine']==1 and reads==before

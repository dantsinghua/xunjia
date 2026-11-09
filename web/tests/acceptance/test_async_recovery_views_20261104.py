"""Both actual recovery pages poll a durable same-job action; APIs are synthetic."""
from pathlib import Path

import pytest
from playwright.sync_api import expect

ROOT=Path(__file__).resolve().parents[3]
JOB='b'*32


@pytest.fixture(params=['vue','standalone'])
def recovery_view(ui,request):
    page,base,*_=ui;page.clock.install()
    state={'enabled':True,'can_upgrade':True,'current_build':'a'*64,'retention_days':30,
        'job':{'id':JOB,'state':'unknown','message':'恢复待处理','created_at':1,'updated_at':2,'can_recover':True,
               'recovery':{'attempts':3,'state':'pending','code':'HEALTH_UNAVAILABLE'}}}
    behavior={'fault':None,'held':[],'hold_gets':False,'held_gets':[],'headers':[]};calls=[]
    def route(r):
        calls.append((r.request.method,r.request.url))
        behavior['headers'].append(r.request.headers.get('authorization',''))
        if r.request.method=='POST':
            assert r.request.url.endswith('/'+JOB+'/recover') and r.request.post_data_json=={}
            if behavior['fault']=='401':r.fulfill(status=401,json={'ok':False,'hint':'登录已过期'});return
            if behavior['fault']=='held':behavior['held'].append(r);return
            state['job'].update(can_recover=False,message='恢复请求已受理，等待后台执行',
                                recovery={'attempts':3,'state':'pending','code':'UPGRADE_RECOVERY_REQUESTED'})
            r.fulfill(status=202,json={'ok':True,'data':state});return
        if behavior['hold_gets']:behavior['held_gets'].append(r);return
        r.fulfill(json={'ok':True,'data':state})
    page.route(base+'/api/system/upgrade**',route)
    page.route(base+'/xunjia/api/system/upgrade**',route)
    if request.param=='standalone':
        page.route(base+'/xunjia/upgrade-recovery',lambda r:r.fulfill(content_type='text/html',body=(ROOT/'deploy/upgrade-recovery.html').read_text()))
        page.goto(base+'/xunjia/upgrade-recovery');button=page.locator('#recover');panel=page.locator('#status')
    else:
        page.goto(base+'/#/link');page.locator('#settings-nav-upgrade').click()
        button=page.get_by_role('button',name='恢复当前任务',exact=True);panel=page.get_by_test_id('upgrade-sync-settings')
    expect(button).to_be_enabled()
    return page,state,behavior,calls,button,panel


def test_accepted_request_polls_pending_running_and_terminal_without_resubmission(recovery_view):
    page,state,behavior,calls,button,panel=recovery_view
    button.click();expect(panel).to_contain_text('恢复请求已受理')
    assert len([call for call in calls if call[0]=='POST'])==1
    if button.count():expect(button).to_be_disabled()
    expect(panel).not_to_contain_text('已回退到升级前版本，旧版服务健康检查通过')
    state['job'].update(message='后台正在恢复旧版',recovery={'attempts':4,'state':'running','code':'UPGRADE_WORKER_INTERRUPTED'},
                        detail={'phase':'rolling_back','rollback':'running','health':'unverified'})
    page.clock.run_for(5100);expect(panel).to_contain_text('后台正在恢复旧版')
    state['job'].update(state='failed',message='已恢复旧版且健康检查通过',recovery={'attempts':4,'state':'complete','code':'UPGRADE_ROLLBACK_SUCCEEDED'},
                        detail={'phase':'failed','rollback':'restored','health':'ready'})
    page.clock.run_for(5100);expect(panel).to_contain_text('已恢复旧版且健康检查通过')
    assert len([call for call in calls if call[0]=='POST'])==1


@pytest.mark.parametrize('fault',['401','identity-change'])
def test_failed_or_changed_identity_cannot_reenable_recovery_from_a_late_response(recovery_view,fault):
    page,state,behavior,calls,button,panel=recovery_view
    behavior['fault']='401' if fault=='401' else 'held'
    button.click()
    if fault=='identity-change':
        page.wait_for_function('true')
        assert behavior['held']
        page.evaluate("localStorage.setItem('xj_auth_token','synthetic-new-owner-token')")
        for r in behavior['held']:r.fulfill(status=202,json={'ok':True,'data':state})
    page.clock.run_for(5100)
    if button.count():
        expect(button).to_be_disabled()
        button.evaluate('button=>button.click()')
    page.clock.run_for(5100)
    assert len([call for call in calls if call[0]=='POST'])==1


@pytest.mark.parametrize('recovery_view',['standalone'],indirect=True)
def test_slow_standalone_status_is_single_flight_and_can_render_terminal(recovery_view):
    page,state,behavior,calls,button,panel=recovery_view
    behavior['hold_gets']=True
    with page.expect_request(lambda req:req.method=='GET' and req.url.endswith('/api/system/upgrade')):
        page.locator('#refresh').click()
    page.clock.run_for(16000)
    assert len(behavior['held_gets'])==1, 'A status response slower than the poll interval must not be perpetually superseded'
    state['job'].update(state='failed',can_recover=False,message='慢查询已完成并显示终态',
                        recovery={'attempts':4,'state':'complete','code':'UPGRADE_ROLLBACK_SUCCEEDED'})
    behavior['held_gets'][0].fulfill(json={'ok':True,'data':state})
    expect(panel).to_contain_text('慢查询已完成并显示终态')
    expect(button).to_be_disabled()
    assert not [call for call in calls if call[0]=='POST']


@pytest.mark.parametrize('recovery_view',['standalone'],indirect=True)
def test_standalone_identity_change_between_requests_stops_polling_before_using_new_token(recovery_view):
    page,state,behavior,calls,button,panel=recovery_view
    state['job']['message']='身份A状态已读取'
    with page.expect_request_finished(lambda req:req.method=='GET' and req.url.endswith('/api/system/upgrade')):
        page.locator('#refresh').click()
    expect(panel).to_contain_text('身份A状态已读取')
    page.evaluate("""() => {
      window.__recoveryIdentityFetches=[];
      const original=window.fetch.bind(window);
      window.fetch=(url,init)=>{window.__recoveryIdentityFetches.push(new Headers(init?.headers).get('Authorization'));return original(url,init)};
    }""")
    before=len(calls)
    page.evaluate("localStorage.setItem('xj_auth_token','synthetic-between-requests-B')")
    page.clock.run_for(15000)
    page.wait_for_function("document.getElementById('recover').disabled || window.__recoveryIdentityFetches.length>0")
    assert page.evaluate('window.__recoveryIdentityFetches')==[], 'Identity fencing must happen before fetch, not after its response'
    assert len(calls)==before, 'An identity switch must be fenced before the next fetch starts'
    assert 'Bearer synthetic-between-requests-B' not in behavior['headers']
    expect(button).to_be_disabled()
    expect(page.locator('#refresh')).to_be_disabled()

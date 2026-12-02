"""Actual recovery HTML in Chromium and actual standalone control ASGI handlers."""
import json
import re
from pathlib import Path
from urllib.parse import urlencode,urlsplit,parse_qs

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright,expect
from tests.acceptance.test_upgrade_recovery_sso_20261102 import make_case,proof,ROOT,JOB

CASES=json.loads(Path(__file__).with_name('recovery_sso_cases_20261102.json').read_text())
KEYS={'userId','user_id','userName','user_name','nickName','nick_name','ts','timestamp','sign','md5','sig','token','secret'}


EXCHANGE = '/xunjia/api/auth/sso'
RETIRE = '/xunjia/api/system/upgrade/session/logout'


def recovery_page(tmp_path,row,*,fault=None,interrupt_exchange=False):
    # Diagnostics need operator rights; with a broken channel the job's own submitter qualifies.
    case=make_case(tmp_path,job_owner='new-owner');body=proof(age=120 if fault=='expired' else 0)
    if fault=='signature':body['sign']='0'*32
    if fault=='partial':body.pop('sign')
    def replace(items):return {key:value.replace('$TS',body['ts']).replace('$SIGN',body.get('sign','')) for key,value in items.items()}
    query={**replace(row['query']),'keep':'1'};fragment={**replace(row['hash']),'panel':'logs'}
    url='http://recovery.invalid/xunjia/?'+urlencode(query)+'#/link?'+urlencode(fragment)
    old=case.valid_old if fault or interrupt_exchange else case.expired
    with TestClient(case.app) as client,sync_playwright() as engine:
        browser=engine.chromium.launch(headless=True);context=browser.new_context(accept_downloads=True)
        context.add_init_script('if (!sessionStorage.getItem("test_seeded")) { localStorage.setItem("xj_auth_token",'
                                +json.dumps(old)+'); sessionStorage.setItem("test_seeded","1") }')
        page=context.new_page();events=[]
        offline = interrupt_exchange
        def route(intercept):
            request=intercept.request;path=urlsplit(request.url).path
            if path=='/xunjia/':
                intercept.fulfill(status=200,content_type='text/html',body=(ROOT/'deploy/upgrade-recovery.html').read_text());return
            if path.startswith('/xunjia/api/'):
                event={'path':path,'method':request.method,'authorization':request.headers.get('authorization',''),'url':page.url}
                if path in (EXCHANGE, RETIRE):
                    event['prior_stored'] = page.evaluate('(old) => localStorage.getItem("xj_auth_token") === old', old)
                if request.method=='POST':event['body']=request.post_data_json
                events.append(event)
                if offline:
                    intercept.abort('internetdisconnected')
                    return
                response=client.request(request.method,path[len('/xunjia'):],
                    headers={'Authorization':request.headers.get('authorization','')},
                    **({'json':request.post_data_json} if request.method=='POST' else {}))
                intercept.fulfill(status=response.status_code,body=response.content,
                    headers={'Content-Type':response.headers.get('content-type','application/json')});return
            intercept.abort()
        page.route('**/*',route)
        try:
            if interrupt_exchange:
                prior_user = case.auth.verify_token(old)
                assert prior_user is not None
                with page.expect_event('requestfailed', predicate=lambda request: urlsplit(request.url).path == RETIRE):
                    page.goto(url)
                page.reload()
                expect(page.locator('#status')).to_contain_text('门户')
                for button in ('refresh', 'log', 'start', 'recover'):
                    expect(page.locator('#'+button)).to_be_disabled()
                expect(page.locator('body')).not_to_contain_text(prior_user.display_name)
                assert page.evaluate('localStorage.getItem("xj_auth_token")') == old
                assert case.auth.verify_token(old) == prior_user
                assert [event['path'] for event in events] == [EXCHANGE, RETIRE]
                assert all(event['method'] == 'POST' and event['authorization'] == 'Bearer '+old
                           and event['prior_stored'] for event in events)
                events.clear()
                offline = False
            page.goto(url)
            if fault or not row['accepted']:
                expect(page.locator('#status')).to_contain_text('登录')
                expect(page.locator('#refresh')).to_be_disabled();expect(page.locator('#log')).to_be_disabled()
                expect(page.locator('#start')).to_be_disabled()
                assert page.evaluate('localStorage.getItem("xj_auth_token")') is None
                expected = [EXCHANGE] if row['accepted'] and fault != 'partial' else []
                assert [event['path'] for event in events] == expected + [RETIRE]
                assert all(event['method'] == 'POST' and event['authorization'] == 'Bearer '+old
                           and event['prior_stored'] for event in events)
                assert case.auth.verify_token(old) is None
            else:
                expect(page.locator('#log')).to_be_enabled();expect(page.locator('#start')).to_be_disabled()
                actual=page.evaluate('localStorage.getItem("xj_auth_token")')
                assert actual!=old and case.auth.verify_token(actual).user_id=='new-owner'
                sso=[event for event in events if event['path']==EXCHANGE]
                assert len(sso)==1 and sso[0]['method']=='POST' and sso[0]['body']==body
                assert sso[0]['authorization'] == 'Bearer '+old and sso[0]['prior_stored']
                assert case.auth.verify_token(old) is None
                assert sso[0]['url']=='http://recovery.invalid/xunjia/?keep=1#/link?panel=logs'
                with page.expect_download() as downloaded:page.locator('#log').click()
                data=Path(downloaded.value.path()).read_text()
                assert JOB in data
                assert all(event['authorization']=='Bearer '+actual for event in events if event['path'] != EXCHANGE)
            parsed=urlsplit(page.url)
            assert not KEYS.intersection(parse_qs(parsed.query))
            assert not KEYS.intersection(parse_qs(parsed.fragment.split('?',1)[-1]))
            assert page.url=='http://recovery.invalid/xunjia/?keep=1#/link?panel=logs'
        finally:context.close();browser.close()


@pytest.mark.parametrize('row',CASES,ids=[item['name'] for item in CASES])
def test_expired_token_fresh_proof_recovers_logs_with_url_cleanup(tmp_path,row):
    recovery_page(tmp_path,row)
    if row['accepted']:
        recovery_page(tmp_path/'offline',row,interrupt_exchange=True)


@pytest.mark.parametrize('fault',['signature','expired','partial'])
def test_bad_proof_clears_prior_valid_token_and_never_reads_prior_identity(tmp_path,fault):
    recovery_page(tmp_path,CASES[0],fault=fault)


def test_actual_recovery_html_busy_error_keeps_same_job_retry_available():
    state={'posts':0,'recovered':False}
    with sync_playwright() as engine:
        browser=engine.chromium.launch(headless=True)
        context=browser.new_context()
        context.add_init_script("localStorage.setItem('xj_auth_token','synthetic-page-token')")
        page=context.new_page()
        def route(intercept):
            request=intercept.request;path=urlsplit(request.url).path
            if path=='/xunjia/':
                intercept.fulfill(status=200,content_type='text/html',body=(ROOT/'deploy/upgrade-recovery.html').read_text());return
            if path=='/xunjia/api/system/upgrade/'+JOB+'/recover':
                assert request.method=='POST' and request.post_data_json=={}
                state['posts']+=1
                if state['posts']==1:
                    intercept.fulfill(status=409,content_type='application/json',body=json.dumps({'ok':False,'code':'UPGRADE_RECOVERY_BUSY','hint':'恢复正在处理，请稍后重试当前任务'}));return
                state['recovered']=True
                intercept.fulfill(status=200,content_type='application/json',body=json.dumps({'ok':True}));return
            if path=='/xunjia/api/system/upgrade':
                assert request.method=='GET','Recovery must not create a new upgrade job'
                data={'can_upgrade':True,'job':{'id':JOB,'state':'failed' if state['recovered'] else 'unknown',
                    'can_recover':not state['recovered'],'message':'旧版已恢复' if state['recovered'] else '等待恢复'}}
                intercept.fulfill(status=200,content_type='application/json',body=json.dumps({'ok':True,'data':data}));return
            intercept.abort()
        page.route('**/*',route)
        try:
            page.goto('http://recovery.invalid/xunjia/')
            expect(page.locator('#recover')).to_be_enabled()
            page.locator('#recover').click()
            expect(page.locator('#status')).to_contain_text(re.compile('UPGRADE_RECOVERY_BUSY|忙|处理中|稍后.*重试'))
            expect(page.locator('#recover')).to_be_enabled()
            assert state['posts']==1
            page.locator('#recover').click()
            expect(page.locator('#status')).to_contain_text('旧版已恢复')
            expect(page.locator('#recover')).to_be_disabled()
            assert state['posts']==2
        finally:context.close();browser.close()

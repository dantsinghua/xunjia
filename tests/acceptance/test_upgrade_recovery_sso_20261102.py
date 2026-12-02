"""Independent SSO recovery gate: actual auth/control, no business app or transport."""
import base64
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from deploy.upgrade_daemon import create_app
from server.auth import AuthConfig,AuthService,AuthUser
from server.upgrade_control import UpgradeStore

ROOT=Path(__file__).resolve().parents[2]
SSO='synthetic-recovery-sso-secret'
SESSION='synthetic-recovery-session-secret-over-thirty-two'
JOB='d'*32
EEB_NGINX_SHA256='9147008fdf72cece2354f591344d12c14ce885239cb480b0f90ba284b8e707ae'


def proof(*,age=0):
    stamp=str(int(time.time())-age)
    body={'userName':'new-owner','nickName':'新身份用户','ts':stamp}
    body['sign']=hashlib.md5(f"{body['userName']}|{body['nickName']}|{stamp}|{SSO}".encode()).hexdigest()
    return body


def make_case(path,*,broken_channel=True,job_owner='prior-owner'):
    prefix=path/'site';(prefix/'config').mkdir(parents=True)
    env=prefix/'config/xunjia.env';env.write_text(f'XUNJIA_SSO_SECRET={SSO}\nXUNJIA_AUTH_SECRET={SESSION}\n');env.chmod(0o600)
    channel=prefix/'config/upgrade-channel.json';channel.write_text('{ deliberately broken channel');channel.chmod(0o600)
    store=UpgradeStore(prefix/'state/upgrade')
    with store.db() as db:db.execute('INSERT INTO job(id,state,owner,created_at,updated_at) VALUES(?,?,?,?,?)',(JOB,'unknown',job_owner,1,1))
    app=create_app(prefix,background=False)
    auth=AuthService(AuthConfig(sso_secret=SSO,session_secret=SESSION, state_dir=str(prefix / "state")))
    expired=AuthService(AuthConfig(sso_secret=SSO,session_secret=SESSION,clock=lambda:time.time()-86410, state_dir=str(prefix / "state"))).issue_token(AuthUser('prior-owner','旧身份'))
    valid_old=auth.issue_token(AuthUser('prior-owner','旧身份'))
    return SimpleNamespace(prefix=prefix,app=app,store=store,auth=auth,expired=expired,valid_old=valid_old)


@pytest.mark.parametrize('legacy',[False,True])
@pytest.mark.parametrize('endpoint',['/api/auth/sso'])
def test_fresh_portal_proof_exchanges_expired_session_without_business_or_valid_channel(tmp_path,legacy,endpoint):
    case=make_case(tmp_path);body=proof()
    if legacy:body={'userId':body['userName'],'userName':body['nickName'],'timestamp':body['ts'],'md5':body['sign']}
    with TestClient(case.app) as client:
        assert client.get('/api/system/upgrade',headers={'Authorization':'Bearer '+case.expired}).status_code==401
        response=client.post(endpoint,json=body)
        if legacy:
            assert response.status_code == 401
            assert 'token' not in response.json()
            assert case.auth.verify_token(case.expired) is None
            return
        assert response.status_code==200,response.text
        token=response.json()['token'];user=case.auth.verify_token(token)
        assert user==AuthUser('new-owner','新身份用户')
        payload=json.loads(base64.urlsafe_b64decode(token.split('.')[0]+'==='))
        assert 86398<=payload['exp']-int(time.time())<=86400
        assert AuthService(AuthConfig(sso_secret=SSO,session_secret=SESSION,clock=lambda:time.time()+86401, state_dir=str(tmp_path / "state"))).verify_token(token) is None
        headers={'Authorization':'Bearer '+token}
        state=client.get('/api/system/upgrade',headers=headers)
        assert state.status_code==200 and state.json()['data']['job']['id']==JOB
        assert state.json()['data']['can_upgrade'] is False
        # Without a readable operator list only the job's own submitter may read its evidence.
        assert client.get('/api/system/upgrade/'+JOB+'/log',headers=headers).status_code==403
        owner={'Authorization':'Bearer '+case.valid_old}
        assert client.get('/api/system/upgrade/'+JOB+'/log',headers=owner).status_code==200
        assert client.post('/api/system/upgrade',headers=headers,json={}).status_code==409
        assert client.get('/api/system/upgrade').status_code==401
        assert client.get('/api/auth/me',headers=headers).status_code==404
        assert response.headers['cache-control']=='no-store'
    with case.store.db() as db:assert db.execute('SELECT COUNT(*) FROM job').fetchone()[0]==1


@pytest.mark.parametrize('fault',['signature','expired','future','missing','forged-name'])
@pytest.mark.parametrize('endpoint',['/api/auth/sso'])
def test_invalid_portal_proof_cannot_reuse_prior_valid_identity(tmp_path,fault,endpoint):
    case=make_case(tmp_path);body=proof(age=120 if fault=='expired' else -120 if fault=='future' else 0)
    if fault=='signature':body['sign']='0'*32
    elif fault=='missing':body={}
    elif fault=='forged-name':body['nickName']='伪造身份'
    with TestClient(case.app) as client:
        response=client.post(endpoint,json=body,headers={'Authorization':'Bearer '+case.valid_old})
        assert response.status_code==401 and 'token' not in response.json()
        assert client.get('/api/system/upgrade').status_code==401
    assert case.store.latest()['state']=='unknown'


def test_nginx_sso_route_is_exact_and_other_auth_and_business_stay_on_business_upstream():
    text=(ROOT/'deploy/nginx-xunjia-locations.conf').read_text()
    blocks=re.findall(r'location\s+([^\{]+)\{([^}]+)\}',text)
    sso=[(selector.strip(),body) for selector,body in blocks if '/api/auth' in selector]
    routes=dict(sso)
    assert list(routes)==['= /xunjia/api/auth/sso']
    assert 'proxy_pass http://127.0.0.1:18771/api/auth/sso;' in routes['= /xunjia/api/auth/sso']
    assert '/api/auth/business-sso' not in routes
    broad=next(body for selector,body in blocks if selector.strip()=='^~ /xunjia/')
    assert 'proxy_pass http://127.0.0.1:18770/;' in broad and 'error_page' not in broad


def test_eeb_frozen_nginx_route_bytes_are_preserved_for_existing_control():
    assert hashlib.sha256((ROOT/'deploy/nginx-xunjia-locations.conf').read_bytes()).hexdigest()==EEB_NGINX_SHA256
    assert '"/api/auth/business-sso"' in (ROOT/'web/src/App.vue').read_text()
    assert "fetch('/xunjia/api/auth/sso'" in (ROOT/'deploy/upgrade-recovery.html').read_text()


@pytest.mark.parametrize('valid',[False,True])
def test_business_sso_without_control_uses_the_same_signature_and_token_contract(tmp_path,valid):
    from server.app import create_app as business_app
    from server.quote_control import QuoteControl
    config=AuthConfig(sso_secret=SSO,session_secret=SESSION, state_dir=str(tmp_path / "state"))
    app=business_app(database_url='sqlite:///'+str(tmp_path/'business.db'),enable_background=False,
        auth_config=config,quote_control=QuoteControl(directory=tmp_path/'quotes'))
    body=proof()
    if not valid:body['sign']='0'*32
    # Only the business ASGI app exists; no control server or proxy is started.
    with TestClient(app) as client:
        response=client.post('/api/auth/business-sso',json=body)
        assert response.status_code==(200 if valid else 401),response.text
        if valid:
            token=response.json()['token']
            assert AuthService(config).verify_token(token)==AuthUser('new-owner','新身份用户')
            assert client.get('/api/auth/me',headers={'Authorization':'Bearer '+token}).status_code==200
        else:
            assert 'token' not in response.json()


def test_recovery_page_matches_existing_sso_parser_matrix():
    result=subprocess.run(['node','web/tests/developer/run.mjs','tests/acceptance/recovery_sso_contract_20261102.test.ts'],
        cwd=ROOT,text=True,capture_output=True,timeout=60)
    assert result.returncode==0,result.stdout+result.stderr
    assert 'pass 8' in result.stdout,result.stdout
    print(result.stdout)


def test_actual_recovery_browser_with_real_sso_and_broken_business():
    result=subprocess.run([sys.executable,'-B','-m','pytest','-q','tests/acceptance/recovery_sso_browser_20261102.py'],
        cwd=ROOT,text=True,capture_output=True,timeout=180)
    assert result.returncode==0,result.stdout+result.stderr
    assert '12 passed' in result.stdout,result.stdout
    print(result.stdout)

"""The operator's saved preference and the shared session ledger survive upgrades."""
import hashlib
import json
import time

import pytest
from fastapi.testclient import TestClient

from deploy.upgrade_daemon import create_app
from server.auth import AuthConfig, AuthService
from server.upgrade_automation import migrate_schedule_defaults, schedule
from server.upgrade_control import UpgradeStore


@pytest.mark.parametrize(('saved','v2','enabled','owner'), [
    (None,False,True,'system'),
    ({'enabled':True,'owner':'system'},False,True,'system'),
    ({'enabled':False,'owner':'system'},True,True,'system'),
    ({'enabled':False,'owner':'operator'},True,False,'operator'),
    ({'enabled':True,'owner':'operator'},True,True,'operator'),
])
def test_upgrade_keeps_operator_choice(tmp_path,saved,v2,enabled,owner):
    store=UpgradeStore(tmp_path/'upgrade')
    if saved is not None:
        store.set('schedule',saved)
    if v2:
        store.set('migration:schedule-default-v2',{'applied':True,'reason':'automatic_upgrade_requires_operator_opt_in'})
    for _ in range(2):
        migrate_schedule_defaults(store)
        assert schedule(store)['enabled'] is enabled
        assert store.get('schedule')=={'enabled':enabled,'owner':owner}


def test_both_services_use_same_session_lifetime_and_logout_ledger(tmp_path):
    config=tmp_path/'config'
    config.mkdir()
    secret='synthetic-test-secret'
    key='local-test-key-'+('a'*32)
    state=tmp_path/'shared-state'
    env=config/'xunjia.env'
    env.write_text(f'XUNJIA_SSO_SECRET={secret}\nXUNJIA_AUTH_SECRET={key}\nXUNJIA_STATE_DIR={state}\n')
    env.chmod(0o600)
    auth=AuthService(AuthConfig(sso_secret=secret,session_secret=key,state_dir=str(state)))
    assert auth.config.token_ttl_seconds==24*3600
    with TestClient(create_app(tmp_path,background=False)) as client:
        ts=str(int(time.time()))
        sig=hashlib.md5(f'op|operator|{ts}|{secret}'.encode()).hexdigest()
        r=client.post('/api/auth/sso',json={'userId':'op','userName':'operator','ts':ts,'sign':sig})
        assert r.status_code==200
        token=r.json()['token']
        assert auth.verify_token(token).user_id=='op'
        assert (state/'auth/session-ledger.json').is_file()
        assert auth.revoke_token(token)
        assert client.get('/api/system/upgrade',headers={'Authorization':'Bearer '+token}).status_code==401


def test_managed_web_rejects_development_login_before_connecting(tmp_path,monkeypatch):
    from server.app import create_app as business_app
    monkeypatch.setenv('XUNJIA_BUSINESS_SERVICE','1')
    with pytest.raises(ValueError,match='MANAGED_DEV_LOGIN_FORBIDDEN'):
        business_app(database_url='sqlite:///:memory:',auth_config=AuthConfig(dev_login=True))

"""2026-11-30 review fixes: maintainer gate, sessions, SSO replay, health exposure, error hints."""
import base64
import hashlib
import hmac
import json
import logging

import pytest
from fastapi.testclient import TestClient

from server.app import create_app
from server.auth import AuthConfig, AuthError, AuthService, AuthUser
from server.quote_control import QuoteControl
from server.quote_credentials import save_quote, snapshot

NOW = 1_800_000_000
SSO = 'review-fix-sso-secret'
SESSION = 'review-fix-session-secret-over-32-bytes'
HINT = {'ok': False, 'hint': '仅配置维护者可以修改共享连接配置'}
CREDS = {'account': 'synthetic-market', 'cookie': 'sid=synthetic-cookie', 'sid': 'synthetic-sid',
         'device_id': 'synthetic-device', 'password': ''}


def config(clock=lambda: NOW, *, tmp_path, **kwargs):
    kwargs.setdefault("state_dir", str(tmp_path / "state"))
    return AuthConfig(sso_secret=SSO, session_secret=SESSION, clock=clock, **kwargs)


def proof(user='alice', name='Alice', ts=NOW):
    ts = str(ts)
    return {'userName': user, 'nickName': name, 'ts': ts,
            'sign': hashlib.md5(f'{user}|{name}|{ts}|{SSO}'.encode()).hexdigest()}


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setenv('XUNJIA_DIFY_MAINTAINERS', 'maintainer')
    seen = {'session': 0}

    async def probe(values):
        return {'ok': True, 'wss_open': True, 'note': 'synthetic'}

    async def session(values, update):
        import asyncio
        seen['session'] += 1
        update(state='streaming', quotes_received=1, quotes_written=1)
        await asyncio.Event().wait()
    control = QuoteControl(directory=tmp_path / 'creds', reader=object(), probe=probe, session=session,
                           db_check=lambda: {'ok': True})
    save_quote(CREDS, control.directory)
    app = create_app(database_url='sqlite:///' + str(tmp_path / 'business.db'), auth_config=config(tmp_path=tmp_path),
                     enable_background=False, quote_control=control)
    headers = {name: {'Authorization': 'Bearer ' + app.state.auth.issue_token(AuthUser(name, name))}
               for name in ('maintainer', 'trader')}
    with TestClient(app) as client:
        yield app, client, headers, control, seen


@pytest.mark.parametrize('method,path', [('PUT', '/api/im/quote'), ('POST', '/api/im/quote/test'),
                                         ('POST', '/api/im/quote/start'), ('POST', '/api/im/quote/stop'),
                                         ('PUT', '/api/im/mq-config'), ('POST', '/api/im/mq-config/test'),
                                         ('PUT', '/api/im/qt-quote'), ('POST', '/api/im/qt-quote/start'),
                                         ('POST', '/api/im/qt-quote/stop'), ('POST', '/api/im/qt-quote/test')])
def test_non_maintainer_cannot_change_shared_connections(desk, method, path):
    app, client, headers, control, seen = desk
    body = {'expected_revision': control.status('x')['revision'], 'account': CREDS['account'], 'cookie': 'sid=changed'}
    if 'qt-quote' in path:
        body = {'expected_revision': app.state.qt_control.status('x')['revision'], 'host': 'qt.invalid'}
    response = client.request(method, path, json=body, headers=headers['trader'])
    assert response.status_code == 403, response.text
    assert response.json() == HINT
    assert snapshot(control.directory) == CREDS and seen['session'] == 0
    assert not control.status('x')['collector_active']


def test_maintainer_still_manages_quote_source(desk):
    app, client, headers, control, seen = desk
    save_quote({'password':'synthetic-operator-password'},control.directory)
    response = client.post('/api/im/quote/start', json={'expected_revision': control.status('x')['revision']},
                           headers=headers['maintainer'])
    assert response.status_code == 200, response.text
    assert client.post('/api/im/quote/stop', headers=headers['maintainer']).status_code == 200


@pytest.mark.parametrize('path', ['/api/im/quote', '/api/im/mq-config', '/api/im/qt-quote'])
def test_status_reports_can_manage(desk, path):
    _, client, headers, _, _ = desk
    assert client.get(path, headers=headers['trader']).json()['data']['can_manage'] is False
    assert client.get(path, headers=headers['maintainer']).json()['data']['can_manage'] is True


def test_ordinary_trader_may_still_claim_own_qt_account_ids(desk):
    app, client, headers, _, _ = desk
    qt = app.state.qt_control
    response = client.put('/api/im/qt-quote', headers=headers['maintainer'], json={
        'expected_revision': qt.status('maintainer')['revision'], 'host': 'qt.invalid', 'port': 9443,
        'username': 'synthetic-login', 'password': 'synthetic-password', 'sender_comp_id': 'TEST',
        'target_comp_id': 'QTRADE', 'qt_account_ids': ['qt-maintainer']})
    assert response.status_code == 200, response.text
    revision = response.json()['data']['revision']
    response = client.put('/api/im/qt-quote', headers=headers['trader'],
                          json={'expected_revision': revision, 'qt_account_ids': ['qt-trader']})
    assert response.status_code == 200, response.text
    assert response.json()['data']['qt_account_ids'] == ['qt-trader']


def test_default_session_is_twenty_four_hours_and_carries_jti(tmp_path):
    clock = [NOW]
    auth = AuthService(config(lambda: clock[0], tmp_path=tmp_path))
    token = auth.issue_token(AuthUser('alice', 'Alice'))
    payload = json.loads(base64.urlsafe_b64decode(token.split('.')[0] + '=='))
    assert auth.config.token_ttl_seconds == 86400 and payload['exp'] == NOW + 86400
    assert len(payload['jti']) == 32
    clock[0] = NOW + 86399
    assert auth.verify_token(token) == AuthUser('alice', 'Alice')
    clock[0] = NOW + 86400
    assert auth.verify_token(token) is None


def test_logout_revokes_current_token_and_survives_restart(tmp_path):
    state = tmp_path / 'state'
    app = create_app(database_url='sqlite:///' + str(tmp_path / 'b.db'), enable_background=False,
                     auth_config=config(state_dir=str(state), tmp_path=tmp_path))
    token = app.state.auth.issue_token(AuthUser('alice', 'Alice'))
    other = app.state.auth.issue_token(AuthUser('alice', 'Alice'))
    with TestClient(app) as client:
        assert client.post('/api/auth/logout').status_code == 401
        headers = {'Authorization': 'Bearer ' + token}
        assert client.get('/api/auth/me', headers=headers).status_code == 200
        response = client.post('/api/auth/logout', headers=headers)
        assert response.status_code == 200 and response.json() == {'ok': True}
        assert client.get('/api/auth/me', headers=headers).status_code == 401
        assert client.get('/api/auth/me', headers={'X-Auth-Token': token}).status_code == 401
        assert client.get('/api/auth/me', headers={'Authorization':'Bearer '+other}).status_code == 200
    restarted = AuthService(config(state_dir=str(state), tmp_path=tmp_path))
    assert restarted.verify_token(token) is None
    assert restarted.verify_token(other) == AuthUser('alice', 'Alice')
    assert (state / 'auth' / 'session-ledger.json').stat().st_mode & 0o077 == 0


def legacy_token(user='alice', exp=NOW + 600):
    encoded = base64.urlsafe_b64encode(json.dumps({'aud': 'xunjia', 'sub': user, 'name': user, 'exp': exp, 'v': 1},
                                                  separators=(',', ':')).encode()).decode().rstrip('=')
    return encoded + '.' + hmac.new(SESSION.encode(), encoded.encode(), hashlib.sha256).hexdigest()


def test_signed_token_without_jti_never_authenticates(tmp_path):
    clock = [NOW]
    auth = AuthService(config(lambda: clock[0], state_dir=str(tmp_path), tmp_path=tmp_path))
    old, kept = legacy_token(), legacy_token('bob')
    assert auth.verify_token(old) is None
    assert not auth.revoke_token(old)
    assert auth.verify_token(old) is None and auth.verify_token(kept) is None
    assert AuthService(config(lambda: clock[0], state_dir=str(tmp_path), tmp_path=tmp_path)).verify_token(old) is None


def test_revocations_are_pruned_after_their_own_expiry(tmp_path):
    clock = [NOW]
    auth = AuthService(config(lambda: clock[0], state_dir=str(tmp_path), tmp_path=tmp_path))
    auth.revoke_token(auth.issue_token(AuthUser('alice', 'Alice')))
    ledger = tmp_path / 'auth' / 'session-ledger.json'
    assert len(json.loads(ledger.read_text())) == 1
    clock[0] = NOW + 86401
    auth.revoke_token(auth.issue_token(AuthUser('bob', 'Bob')))
    assert len(json.loads(ledger.read_text())) == 1


def test_websocket_rejects_revoked_token(tmp_path):
    app = create_app(database_url='sqlite:///' + str(tmp_path / 'b.db'), enable_background=False, auth_config=config(tmp_path=tmp_path))
    token = app.state.auth.issue_token(AuthUser('alice', 'Alice'))
    app.state.auth.revoke_token(token)
    with TestClient(app) as client, client.websocket_connect('/ws/quote') as ws:
        ws.send_json({'op': 'auth', 'token': token})
        with pytest.raises(Exception):
            ws.receive_json()


def test_portal_signature_redeems_once_within_window(tmp_path):
    auth = AuthService(config(state_dir=str(tmp_path), tmp_path=tmp_path))
    assert auth.verify_sso(proof()).user_id == 'alice'
    with pytest.raises(AuthError, match='已使用'):
        auth.verify_sso(proof())
    with pytest.raises(AuthError, match='已使用'):
        AuthService(config(state_dir=str(tmp_path), tmp_path=tmp_path)).verify_sso(proof())
    assert auth.verify_sso(proof(ts=NOW + 1)).user_id == 'alice'


def test_portal_signature_replay_rejected_over_http(tmp_path):
    app = create_app(database_url='sqlite:///' + str(tmp_path / 'b.db'), enable_background=False, auth_config=config(tmp_path=tmp_path))
    with TestClient(app) as client:
        assert client.post('/api/auth/business-sso', json=proof()).status_code == 200
        replay = client.post('/api/auth/business-sso', json=proof())
        assert replay.status_code == 401 and 'token' not in replay.json()


@pytest.mark.parametrize('user,name', [('ali|ce', 'Alice'), ('alice', 'Al|ice')])
def test_separator_inside_portal_fields_is_rejected(user, name, tmp_path):
    with pytest.raises(AuthError, match='登录参数无效'):
        AuthService(config(tmp_path=tmp_path)).verify_sso(proof(user, name))


def test_dev_login_warns_and_is_flagged_in_health(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger='server.app')
    app = create_app(database_url='sqlite:///' + str(tmp_path / 'b.db'), enable_background=False,
                     auth_config=config(dev_login=True, tmp_path=tmp_path))
    assert any('XUNJIA_AUTH_DEV_LOGIN' in record.getMessage() for record in caplog.records)
    with TestClient(app) as client:
        assert client.get('/api/health').json()['data']['dev_login_enabled'] is True


def test_anonymous_health_returns_only_deployment_identity_and_status(tmp_path):
    app = create_app(database_url='sqlite:///' + str(tmp_path / 'b.db'), enable_background=False, auth_config=config(tmp_path=tmp_path))
    with app.state.repository.db.transaction() as tx:
        tx.execute('DROP TABLE xj2_audit')
    headers = {'Authorization': 'Bearer ' + app.state.auth.issue_token(AuthUser('ops', 'ops'))}
    with TestClient(app) as client:
        for path in ('/api/health', '/api/health/ready', '/api/health/automation'):
            public = client.get(path).json()['data']
            assert {'service', 'build_id', 'release_id', 'boot_id', 'pid', 'ready', 'reasons'} <= public.keys()
            assert not {'schema', 'database_ready', 'analysis_blockers', 'background_enabled'} & public.keys()
            assert 'xj2_audit' not in json.dumps(public)
            detail = client.get(path, headers=headers).json()['data']
            assert 'xj2_audit' in detail['schema']['missing_tables']


def test_schema_introspection_is_cached_between_probes(tmp_path, monkeypatch):
    import server.health as health
    calls = []
    original = health.schema_health
    monkeypatch.setattr(health, 'schema_health', lambda repo: calls.append(1) or original(repo))
    app = create_app(database_url='sqlite:///' + str(tmp_path / 'b.db'), enable_background=False, auth_config=config(tmp_path=tmp_path))
    with TestClient(app) as client:
        for _ in range(5):
            assert client.get('/api/health/ready').status_code == 200
    assert len(calls) == 1


def test_unclassified_value_error_text_is_not_returned(tmp_path):
    app = create_app(database_url='sqlite:///' + str(tmp_path / 'b.db'), enable_background=False, auth_config=config(tmp_path=tmp_path))

    @app.get('/api/review-fix/internal')
    def internal():
        int('internal-detail-xyz')

    @app.get('/api/review-fix/business')
    def business():
        raise ValueError('请选择1到500只明确债券')

    @app.get('/api/review-fix/coded')
    def coded():
        exc = ValueError('采集端未就绪')
        exc.code = 'COLLECTOR_NOT_READY'
        raise exc
    headers = {'Authorization': 'Bearer ' + app.state.auth.issue_token(AuthUser('ops', 'ops'))}
    with TestClient(app) as client:
        response = client.get('/api/review-fix/internal', headers=headers)
        assert response.status_code == 400 and 'internal-detail-xyz' not in response.text
        response = client.get('/api/review-fix/business', headers=headers)
        assert response.json()['hint'] == '请选择1到500只明确债券'
        assert client.get('/api/review-fix/coded', headers=headers).status_code == 503

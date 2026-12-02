"""Review lifecycle gates, with synthetic sessions and an advancing fake clock."""
import asyncio
from types import SimpleNamespace

import pytest
import httpx

import server.quote_control as module
from collector.qb_gateway import QuoteAuthenticationError
from server.quote_control import QuoteControl
from server.quote_credentials import save_quote, snapshot, revision, QuoteCredentialsBusy
from server.quote_deployment import QuoteDeploymentBusy


CREDS = dict(account='synthetic-review', password='synthetic-password',
             cookie='sid=synthetic-old', sid='synthetic-old', device_id='synthetic-device')


def denied():
    request = httpx.Request('GET', 'https://synthetic.invalid/token')
    return httpx.HTTPStatusError('synthetic explicit auth rejection', request=request,
                                response=httpx.Response(401, request=request))


@pytest.mark.parametrize('state', ['subscribed', 'streaming'])
def test_ack_or_one_quote_cannot_reset_password_login_rate_limit(tmp_path, monkeypatch, state):
    now = [1000.0]
    login_times = []
    calls = []
    original_sleep = asyncio.sleep
    async def sleep(delay):
        now[0] += delay
        await original_sleep(0)
    monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0]))
    monkeypatch.setattr(module.asyncio, 'sleep', sleep)
    def login(account, password):
        login_times.append(now[0])
        return dict(cookie='sid=synthetic-new', sid='synthetic-new')
    async def session(values, update):
        calls.append(values)
        update(state=state, quotes_received=int(state == 'streaming'))
        if len(calls) >= 6:
            raise asyncio.CancelledError()
        raise denied()
    control = QuoteControl(directory=tmp_path / 'credentials', reader=object(),
                           session=session, login=login)
    save_quote(CREDS, control.directory)
    async def run():
        try:
            await control._supervise(CREDS)
        except asyncio.CancelledError:
            pass
    asyncio.run(run())
    assert login_times, 'Authentication denial must reach the synthetic password client'
    assert len(login_times) <= 3, 'ACKs and single quotes cannot renew the failure budget'
    assert all(b - a >= 60 for a, b in zip(login_times, login_times[1:])), login_times


def test_cookie_only_token_expiry_reconnects_without_password(tmp_path):
    calls = []
    async def session(values, update):
        calls.append(dict(values))
        if len(calls) == 1:
            raise QuoteAuthenticationError('QUOTE_TOKEN_EXPIRED')
        raise asyncio.CancelledError()
    control = QuoteControl(directory=tmp_path / 'credentials', session=session,
        login=lambda *args: pytest.fail('Cookie token expiry must not invoke password login'))
    values = {**CREDS, 'password': ''}
    save_quote(values, control.directory)
    async def run():
        try:
            await control._supervise(values)
        except asyncio.CancelledError:
            pass
    asyncio.run(run())
    assert len(calls) == 2, 'Expired token must retry existing Cookie before requiring password'


@pytest.mark.parametrize('healthy', [False, True])
def test_short_token_rotation_keeps_healthy_quote_stream_but_bounds_empty_expiry(tmp_path, monkeypatch, healthy):
    now = [1000.0]
    sessions, logins, sleeps = [], [], []
    original_sleep = asyncio.sleep
    async def advance(delay):
        sleeps.append(delay)
        now[0] += delay
        await original_sleep(0)
    monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0]))
    monkeypatch.setattr(module.asyncio, 'sleep', advance)
    async def session(values, update):
        sessions.append(True)
        if len(sessions) == 7:
            raise asyncio.CancelledError()
        if healthy:
            for count in range(1, 7):
                now[0] += 10
                update(state='streaming', quotes_received=count, quotes_written=count)
        else:
            update(state='subscribed')
        raise QuoteAuthenticationError('QUOTE_TOKEN_EXPIRED')
    values = {**CREDS, 'password': ''}
    control = QuoteControl(directory=tmp_path / 'credentials', session=session,
                           login=lambda *args: logins.append(True))
    save_quote(values, control.directory)
    async def run():
        try:
            await control._supervise(values)
        except asyncio.CancelledError:
            pass
    asyncio.run(run())
    assert logins == [], 'Routine token expiry must never require password login'
    if healthy:
        assert len(sessions) == 7, 'Six normal 60-second token rotations must not exhaust the failure budget'
    else:
        # Empty expiries stay paced: three fast retries, then the five-minute cadence.
        assert sleeps == [5, 10, 30, 300, 300, 300]


def test_revision_lock_wait_does_not_consume_password_attempt_budget(tmp_path, monkeypatch):
    control = QuoteControl(directory=tmp_path / 'credentials', login=lambda *args:
        logins.append(True) or dict(cookie='sid=synthetic-new', sid='synthetic-new'))
    save_quote(CREDS, control.directory)
    logins = []
    reads = []
    original_revision = module.session_revision
    original_sleep = asyncio.sleep
    def locked_revision(*args):
        reads.append(True)
        if len(reads) <= 3:
            raise QuoteCredentialsBusy()
        return original_revision(*args)
    async def sleep(delay):
        await original_sleep(0)
    async def session(values, update):
        if logins:
            raise asyncio.CancelledError()
        raise denied()
    control._session = session
    monkeypatch.setattr(module, 'session_revision', locked_revision)
    monkeypatch.setattr(module.asyncio, 'sleep', sleep)
    async def run():
        try:
            await control._supervise(CREDS)
        except asyncio.CancelledError:
            pass
    asyncio.run(run())
    assert logins == [True], 'Three busy reads are zero password attempts, not exhausted authentication'


def test_invalid_credential_symlink_only_disables_quote_component(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from server.app import create_app
    from server.auth import AuthConfig, AuthUser
    target = tmp_path / 'actual-credentials'
    target.mkdir()
    link = tmp_path / 'credentials-link'
    link.symlink_to(target, target_is_directory=True)
    monkeypatch.setenv('QB_CONFIG_DIR', str(link))
    monkeypatch.setenv('XUNJIA_QT_CONFIG', str(tmp_path / 'qt.json'))
    app = create_app(database_url='sqlite:///' + str(tmp_path / 'business.db'),
        enable_background=False, auth_config=AuthConfig(sso_secret='synthetic', session_secret='s' * 40, state_dir=str(tmp_path / "state")))
    with TestClient(app) as client:
        assert client.get('/api/health/ready').status_code == 200
        token = app.state.auth.issue_token(AuthUser('review', 'Review'))
        response = client.get('/api/im/quote', headers={'Authorization': 'Bearer ' + token})
        assert 'QUOTE_CREDENTIAL_PATH_INVALID' in response.text
    assert list(target.iterdir()) == [], 'An invalid path must never be silently used or repaired'


def test_background_login_does_not_invalidate_user_edit_revision(tmp_path):
    control = QuoteControl(directory=tmp_path / 'credentials', login=lambda *args:
                           dict(cookie='sid=synthetic-new', sid='synthetic-new'))
    save_quote(CREDS, control.directory)
    before = revision(control.directory, control.runtime_directory)
    control._refresh_login(CREDS)
    assert revision(control.directory, control.runtime_directory) == before


@pytest.mark.parametrize('busy', [QuoteDeploymentBusy, QuoteCredentialsBusy])
def test_authenticated_pending_result_waits_for_persistence_without_relogin(tmp_path, monkeypatch, busy):
    logins = []
    control = QuoteControl(directory=tmp_path / 'credentials', login=lambda *args:
        logins.append(True) or dict(cookie='sid=review-new', sid='review-new'))
    save_quote(CREDS, control.directory)
    attempts = []
    original_save = module.save_quote
    def busy_once(*args, **kwargs):
        attempts.append(True)
        if len(attempts) == 1:
            raise busy()
        return original_save(*args, **kwargs)
    monkeypatch.setattr(module, 'save_quote', busy_once)
    with pytest.raises(busy):
        control._refresh_login(CREDS)
    control._refresh_login(CREDS)
    assert logins == [True], 'Persistence contention cannot trigger another external password request'
    assert snapshot(control.directory)['sid'] == 'review-new'


def test_late_login_result_cannot_overwrite_a_new_operator_identity(tmp_path):
    directory = tmp_path / 'credentials'
    save_quote(CREDS, directory)
    changed = {**CREDS, 'account': 'synthetic-other', 'password': 'other-password',
               'cookie': 'sid=other', 'sid': 'other'}
    def login(*args):
        save_quote(changed, directory)
        return dict(cookie='sid=old-identity-result', sid='old-identity-result')
    control = QuoteControl(directory=directory, login=login)
    with pytest.raises(ValueError, match='QUOTE_CONFIG_CHANGED'):
        control._refresh_login(CREDS)
    assert snapshot(directory) == changed


def test_pending_stop_survives_controller_reconstruction_and_unlocked_startup(tmp_path):
    import json
    from tests.acceptance.test_fix9_upgrade_fence_20261104 import exclusive
    prefix = tmp_path / 'site'
    directory = prefix / 'config/innodealing'
    started = []
    async def session(values, update):
        started.append(True)
        update(state='streaming')
        await asyncio.Event().wait()
    def controller():
        return QuoteControl(directory=directory, reader=object(), session=session,
                            db_check=lambda: {'ok': True})
    save_quote(CREDS, directory)
    async def run():
        first = controller()
        await first.start('operator', {'expected_revision': first.status('operator')['revision']})
        while not started:
            await asyncio.sleep(0)
        assert json.loads((directory / 'collector-state.json').read_text())['enabled'] is True
        with exclusive(prefix / 'state/upgrade/operation.lock'):
            await first.stop('operator')
            assert not first.status('operator')['collector_active']
            assert json.loads((directory / 'collector-state.json').read_text())['enabled'] is True
        # A genuinely new object must inspect the durable stop marker before
        # acting on the stale enabled=True in the protected configuration.
        second = controller()
        try:
            await second._resume()
            assert started == [True]
            assert not second.status('operator')['collector_active']
            assert json.loads((directory / 'collector-state.json').read_text())['enabled'] is False
        finally:
            await first.shutdown()
            await second.shutdown()
    asyncio.run(run())


@pytest.mark.parametrize('failure', [QuoteDeploymentBusy, QuoteCredentialsBusy, OSError])
def test_stop_releases_current_session_even_when_persistence_fails(tmp_path, monkeypatch, failure):
    control = QuoteControl(directory=tmp_path / 'credentials', reader=object())
    save_quote(CREDS, control.directory)
    closed = []
    async def running():
        try:
            await asyncio.Event().wait()
        finally:
            closed.append(True)
    def fail(value):
        raise failure()
    monkeypatch.setattr(control, '_desired', fail)
    async def run():
        task = control._task = asyncio.create_task(running())
        await asyncio.sleep(0)
        try:
            try:
                await control.stop('operator')
            except (QuoteDeploymentBusy, QuoteCredentialsBusy, OSError):
                pass
            assert task.done() and closed == [True], 'Persistence failure must not leave collection running'
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(run())

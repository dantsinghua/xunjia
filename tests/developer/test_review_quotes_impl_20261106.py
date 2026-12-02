"""Developer regression cases; synthetic accounts and private temporary state only."""
import asyncio
from contextlib import contextmanager
import json
from types import SimpleNamespace

import httpx
import pytest

from collector.qb_gateway import QuoteAuthenticationError
from server import quote_control as module
from server import quote_credentials as credentials
from server.quote_control import QuoteControl
from server.quote_deployment import QuoteDeploymentBusy

VALUES = dict(account='synthetic', password='synthetic-password', cookie='sid=old',
              sid='old', device_id='synthetic-device')


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    sleeps = []
    original = asyncio.sleep
    async def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds
        await original(0)
    monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0]))
    monkeypatch.setattr(asyncio, 'sleep', sleep)
    return now, sleeps


def denied():
    response = httpx.Response(401, request=httpx.Request('POST', 'https://synthetic.invalid'))
    return httpx.HTTPStatusError('synthetic rejection', request=response.request, response=response)


def test_cookie_only_expiry_reconnects_with_same_identity(tmp_path, clock):
    values = {**VALUES, 'password': ''}
    credentials.save_quote(values, tmp_path)
    sessions = []
    async def session(current, update):
        sessions.append(current)
        if len(sessions) == 1:
            raise QuoteAuthenticationError('QUOTE_TOKEN_EXPIRED')
        raise asyncio.CancelledError
    control = QuoteControl(directory=tmp_path, session=session)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(control._supervise(values))
    assert len(sessions) == 2 and sessions[1] == values


@pytest.mark.parametrize('stage', ['subscribed', 'streaming'])
def test_ack_and_single_quote_cannot_reset_password_budget(tmp_path, clock, stage):
    credentials.save_quote(VALUES, tmp_path)
    calls = []
    def login(*args):
        calls.append(clock[0][0])
        return {'cookie': 'sid=new', 'sid': 'new'}
    async def session(values, update):
        update(state=stage, quotes_received=1)
        if len(calls) >= 6:
            raise asyncio.CancelledError
        raise denied()
    control = QuoteControl(directory=tmp_path, session=session, login=login)
    async def run():
        try:
            await control._supervise(VALUES)
        except asyncio.CancelledError:
            pass
    asyncio.run(run())
    assert len(calls) == 3
    assert calls[1] - calls[0] >= 60
    assert calls[2] - calls[1] >= 120


def test_background_session_save_preserves_user_revision_and_rejects_old_identity(tmp_path):
    credentials.save_quote(VALUES, tmp_path)
    expected = credentials.revision(tmp_path)
    control = QuoteControl(directory=tmp_path, login=lambda *_: {'cookie': 'sid=new', 'sid': 'new'})
    control._refresh_login(VALUES)
    assert credentials.revision(tmp_path) == expected
    credentials.save_quote({'account': 'other', 'password': 'other-password'}, tmp_path)
    with pytest.raises(ValueError, match='QUOTE_CONFIG_CHANGED'):
        control._refresh_login(VALUES)
    assert credentials.snapshot(tmp_path)['account'] == 'other'


def test_login_result_is_reused_after_save_busy(tmp_path, monkeypatch):
    credentials.save_quote(VALUES, tmp_path)
    calls = []
    def login(*args):
        calls.append(True)
        return {'cookie': 'sid=new', 'sid': 'new'}
    original = module.save_quote
    saved = []
    def save(*args, **kwargs):
        saved.append(True)
        if len(saved) == 1:
            raise QuoteDeploymentBusy()
        return original(*args, **kwargs)
    monkeypatch.setattr(module, 'save_quote', save)
    control = QuoteControl(directory=tmp_path, login=login)
    with pytest.raises(QuoteDeploymentBusy):
        control._refresh_login(VALUES)
    result = control._refresh_login(VALUES)
    assert calls == [True] and result['sid'] == 'new'


def test_stop_cancels_before_busy_save_and_restart_honors_pending_intent(tmp_path, monkeypatch):
    credentials.save_quote(VALUES, tmp_path)
    (tmp_path / 'collector-state.json').write_text('{"enabled":true}')
    active = []
    closed = []
    async def session(*args):
        active.append(True)
        try:
            await asyncio.Event().wait()
        finally:
            closed.append(True)
    @contextmanager
    def busy(*args):
        raise QuoteDeploymentBusy()
        yield
    async def run():
        control = QuoteControl(directory=tmp_path, session=session, reader=object(), db_check=lambda: {'ok': True})
        await control.start('user', persist=False)
        while not active:
            await asyncio.sleep(0)
        monkeypatch.setattr(module, 'deployment_guard', busy)
        try:
            result = await control.stop('user')
            assert closed == [True] and result['collector_active'] is False
            assert result['code'] == 'QUOTE_STOP_PENDING'
            other = QuoteControl(directory=tmp_path, session=session, reader=object(), db_check=lambda: {'ok': True})
            await other.startup()
            await asyncio.sleep(.01)
            await other.shutdown()
            assert active == [True]
            assert json.loads((tmp_path / 'collector-state.json').read_text())['enabled'] is True
        finally:
            await control.shutdown()
    asyncio.run(run())


def test_unsafe_quote_path_only_disables_quote_component(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from server.app import create_app
    from server.auth import AuthConfig
    actual = tmp_path / 'real'
    actual.mkdir()
    link = tmp_path / 'link'
    link.symlink_to(actual, target_is_directory=True)
    monkeypatch.setenv('QB_CONFIG_DIR', str(link))
    app = create_app(database_url='sqlite:///' + str(tmp_path / 'business.db'),
                     enable_background=False, auth_config=AuthConfig(sso_secret='synthetic', session_secret='s' * 40, state_dir=str(tmp_path / "state")))
    with TestClient(app) as client:
        assert client.get('/api/health/ready').status_code == 200
        status = app.state.quote_control.status('user')
        assert status['code'] == 'QUOTE_CREDENTIAL_PATH_INVALID'
        assert status['collector_active'] is False
        assert list(actual.iterdir()) == []


def test_prelogin_credential_lock_does_not_consume_password_budget(tmp_path, monkeypatch, clock):
    credentials.save_quote(VALUES, tmp_path)
    checks = []; calls = []
    original = module.session_revision
    def locked(*args):
        checks.append(True)
        if len(checks) <= 4:
            raise credentials.QuoteCredentialsBusy()
        return original(*args)
    monkeypatch.setattr(module, 'session_revision', locked)
    def login(*args):
        calls.append(True)
        return {'cookie': 'sid=new', 'sid': 'new'}
    async def session(values, update):
        if values['sid'] == 'new':
            raise asyncio.CancelledError
        raise denied()
    control = QuoteControl(directory=tmp_path, session=session, login=login)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(control._supervise(VALUES))
    assert len(checks) == 5 and calls == [True]


@pytest.mark.parametrize('error', ['QUOTE_TOKEN_EXPIRED', 'QUOTE_TOKEN_MISSING', 'QUOTE_TOKEN_EXPIRY_INVALID'])
def test_bad_token_is_bounded_and_never_guessed_to_mean_password_rejection(tmp_path, clock, error):
    credentials.save_quote(VALUES, tmp_path)
    calls = []; connections = []
    def login(*args):
        calls.append(True)
        return {'cookie': 'sid=new', 'sid': 'new'}
    async def session(values, update):
        connections.append(True)
        if len(connections) > 6:
            raise asyncio.CancelledError
        update(state='subscribed')
        raise QuoteAuthenticationError(error)
    control = QuoteControl(directory=tmp_path, session=session, login=login)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(control._supervise(VALUES))
    # Bounded pacing: three fast retries, then the five-minute cadence; never a password login.
    assert not calls and len(connections) == 7
    assert clock[1] == [5, 10, 30, 300, 300, 300]


def test_five_minutes_of_continuous_quotes_restores_failure_budget(tmp_path, clock):
    credentials.save_quote(VALUES, tmp_path)
    calls = []; connections = []
    def login(*args):
        calls.append(clock[0][0])
        return {'cookie': 'sid=new', 'sid': 'new'}
    async def session(values, update):
        connections.append(True)
        if len(connections) == 4:
            for count in range(1, 8):
                update(state='streaming', quotes_received=count)
                clock[0][0] += 50
        if len(connections) == 5:
            raise asyncio.CancelledError
        raise denied()
    control = QuoteControl(directory=tmp_path, session=session, login=login)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(control._supervise(VALUES))
    assert len(calls) == 4
    assert all(right-left >= 60 for left, right in zip(calls, calls[1:]))


def test_pending_login_cannot_overwrite_a_later_user_edit(tmp_path, monkeypatch):
    credentials.save_quote(VALUES, tmp_path)
    calls = []
    def login(*args):
        calls.append(True)
        return {'cookie': 'sid=new', 'sid': 'new'}
    original = module.save_quote
    def busy(*args, **kwargs):
        raise credentials.QuoteCredentialsBusy()
    monkeypatch.setattr(module, 'save_quote', busy)
    control = QuoteControl(directory=tmp_path, login=login)
    with pytest.raises(credentials.QuoteCredentialsBusy):
        control._refresh_login(VALUES)
    credentials.save_quote({'account': 'other', 'password': 'other-password'}, tmp_path)
    monkeypatch.setattr(module, 'save_quote', original)
    with pytest.raises(ValueError, match='QUOTE_CONFIG_CHANGED'):
        control._refresh_login(credentials.snapshot(tmp_path))
    assert credentials.snapshot(tmp_path)['account'] == 'other' and calls == [True]


def test_pending_stop_is_flushed_before_restart_can_resume(tmp_path):
    credentials.save_quote(VALUES, tmp_path)
    (tmp_path / 'collector-state.json').write_text('{"enabled":true}')
    runtime = credentials.resolve_runtime_directory(tmp_path)
    credentials.stop_intent(runtime, pending=True)
    sessions = []
    async def session(*args):
        sessions.append(True)
    control = QuoteControl(directory=tmp_path, session=session, reader=object(), db_check=lambda: {'ok': True})
    asyncio.run(control._resume())
    assert not sessions and not credentials.stop_intent(runtime)
    assert json.loads((tmp_path / 'collector-state.json').read_text()) == {'enabled': False}


def test_start_generating_first_session_preserves_edit_revision(tmp_path):
    credentials.save_quote({'account': 'synthetic', 'password': 'synthetic-password'}, tmp_path)
    before = credentials.revision(tmp_path)
    async def session(*args):
        await asyncio.Event().wait()
    control = QuoteControl(directory=tmp_path, reader=object(), session=session,
        login=lambda *_: {'cookie': 'sid=new', 'sid': 'new'}, db_check=lambda: {'ok': True})
    async def run():
        await control.start('user', {'expected_revision': before})
        try:
            assert credentials.revision(tmp_path) == before
        finally:
            await control.stop('user', persist=False)
    asyncio.run(run())


@pytest.mark.parametrize('period', [10, 60])
def test_continuous_short_token_rotations_do_not_spend_failure_budget(tmp_path, clock, period):
    credentials.save_quote(VALUES, tmp_path)
    sessions = []
    async def session(values, update):
        sessions.append(True)
        if len(sessions) == 7:
            raise asyncio.CancelledError
        for count in range(1, 7):
            clock[0][0] += period / 6
            update(state='streaming', quotes_received=count)
        raise QuoteAuthenticationError('QUOTE_TOKEN_EXPIRED')
    control = QuoteControl(directory=tmp_path, session=session,
                           login=lambda *_: pytest.fail('Normal token rotation cannot use the password'))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(control._supervise(VALUES))
    assert len(sessions) == 7
    assert sum(clock[1]) == 0


def test_stable_quote_window_crosses_normal_token_rotations(tmp_path, clock):
    credentials.save_quote(VALUES, tmp_path)
    sessions = []; logins = []
    def login(*args):
        logins.append(clock[0][0])
        return {'cookie': 'sid=new', 'sid': 'new'}
    async def session(values, update):
        sessions.append(True)
        index = len(sessions)
        if index <= 3 or index == 10:
            raise denied()
        if index == 11:
            raise asyncio.CancelledError
        for count in range(1, 7):
            clock[0][0] += 10
            update(state='streaming', quotes_received=count)
        raise QuoteAuthenticationError('QUOTE_TOKEN_EXPIRED')
    control = QuoteControl(directory=tmp_path, session=session, login=login)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(control._supervise(VALUES))
    assert len(sessions) == 11 and len(logins) == 4


def test_instant_quote_burst_then_expiry_is_still_bounded(tmp_path, clock):
    credentials.save_quote(VALUES, tmp_path)
    sessions = []
    async def session(values, update):
        sessions.append(True)
        for count in range(1, 7):
            update(state='streaming', quotes_received=count)
        if len(sessions) > 6:
            raise asyncio.CancelledError
        raise QuoteAuthenticationError('QUOTE_TOKEN_EXPIRED')
    control = QuoteControl(directory=tmp_path, session=session,
                           login=lambda *_: pytest.fail('Token rejection is not a password rejection'))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(control._supervise(VALUES))
    assert len(sessions) == 7 and clock[1] == [5, 10, 30, 300, 300, 300]


def test_real_failure_breaks_stability_across_token_rotations(tmp_path, clock):
    credentials.save_quote(VALUES, tmp_path)
    sessions = []; logins = []
    def login(*args):
        logins.append(True)
        return {'cookie': 'sid=new', 'sid': 'new'}
    async def session(values, update):
        sessions.append(True)
        index = len(sessions)
        if index <= 3 or index == 11:
            raise denied()
        if index == 7:
            raise ConnectionError('synthetic connection failed')
        if index > 11:
            raise asyncio.CancelledError
        for count in range(1, 7):
            clock[0][0] += 10
            update(state='streaming', quotes_received=count)
        raise QuoteAuthenticationError('QUOTE_TOKEN_EXPIRED')
    control = QuoteControl(directory=tmp_path, session=session, login=login)
    asyncio.run(control._supervise(VALUES))
    assert len(sessions) == 11 and len(logins) == 3
    assert control.status('user')['collector_state'] == 'auth_failed'


def test_stale_quotes_do_not_qualify_token_rotation_as_continuous_feed(tmp_path, clock):
    credentials.save_quote(VALUES, tmp_path)
    sessions = []
    async def session(values, update):
        sessions.append(True)
        for count in (1, 2):
            clock[0][0] += 10
            update(state='streaming', quotes_received=count)
        clock[0][0] += 61
        if len(sessions) > 6:
            raise asyncio.CancelledError
        raise QuoteAuthenticationError('QUOTE_TOKEN_EXPIRED')
    control = QuoteControl(directory=tmp_path, session=session)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(control._supervise(VALUES))
    assert len(sessions) == 7 and clock[1] == [5, 10, 30, 300, 300, 300]

"""Missing quote modules must never masquerade as database or auth failures."""
import asyncio
import builtins

from server.quote_control import QuoteControl, check_database
from server.quote_credentials import snapshot


def reject_collector(monkeypatch):
    original = builtins.__import__

    def importing(name, *args, **kwargs):
        if name == 'collector' or name.startswith('collector.'):
            raise ModuleNotFoundError('synthetic missing collector')
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', importing)


def test_missing_collector_is_not_database_unavailable(monkeypatch):
    reject_collector(monkeypatch)
    result = check_database({'host': 'synthetic-do-not-connect'})
    assert result['ok'] is False
    assert result['code'] == 'QUOTE_RUNTIME_UNAVAILABLE'
    assert 'collector' in result['note']


def test_missing_collector_probe_returns_actionable_result(monkeypatch, tmp_path):
    reject_collector(monkeypatch)
    control = QuoteControl(directory=tmp_path, reader=object(), db_check=lambda: {'ok':True})
    result = asyncio.run(control.test('synthetic-user', {'account':'probe-test-user','password':'probe-test-value','expected_revision':control.status('synthetic-user')['revision']}))
    assert result['ok'] is False and result['wss_open'] is False
    assert result['code'] == 'QUOTE_RUNTIME_UNAVAILABLE'
    assert result['saved'] is False
    assert not any(snapshot(tmp_path).values())


def test_missing_runtime_stops_supervisor_without_network_retry(tmp_path):
    calls = []

    async def session(values, update):
        calls.append(True)
        raise ModuleNotFoundError('synthetic missing collector dependency')

    async def run():
        control = QuoteControl(directory=tmp_path, session=session)
        await asyncio.wait_for(control._supervise({}), timeout=0.1)
        assert control.status('synthetic-user')['code'] == 'QUOTE_RUNTIME_UNAVAILABLE'
        assert control.status('synthetic-user')['collector_state'] == 'error'

    asyncio.run(run())
    assert calls == [True]


def test_missing_login_module_prevents_saving_credentials(monkeypatch, tmp_path):
    import pytest
    from server.quote_control import QuoteConfigurationError

    reject_collector(monkeypatch)
    control = QuoteControl(directory=tmp_path, reader=object(), db_check=lambda: {'ok': True})
    before = snapshot(tmp_path)
    request = {
        'account': 'probe-test-user', 'password': 'probe-test-value',
        'expected_revision': control.status('test-operator')['revision'],
    }
    with pytest.raises(QuoteConfigurationError) as missing:
        asyncio.run(control.save('test-operator', request))
    assert missing.value.code == 'QUOTE_RUNTIME_UNAVAILABLE'
    assert snapshot(tmp_path) == before


def test_missing_login_module_releases_start_lease_and_reports_why_resume_stopped(monkeypatch, tmp_path):
    import pytest
    from server.quote_control import QuoteConfigurationError
    from server.quote_credentials import QuoteFileLease, save_quote

    user = 'test-operator'
    control = QuoteControl(directory=tmp_path, reader=object(), db_check=lambda: {'ok': True})
    save_quote({'account':'test-market-user', 'password':'test-market-value'}, tmp_path)
    before = snapshot(tmp_path)
    revision = control.status(user)['revision']
    reject_collector(monkeypatch)

    async def exercise():
        with pytest.raises(QuoteConfigurationError) as failed:
            await control.start(user, {'expected_revision': revision})
        assert failed.value.code == 'QUOTE_RUNTIME_UNAVAILABLE'
        assert not (tmp_path / 'collector-state.json').exists()
        with QuoteFileLease(control.runtime_directory / 'collector.lock'):
            assert snapshot(tmp_path) == before
        control._desired(True)
        await control.startup()
        await asyncio.wait_for(control._resume_task, 2)
        status = control.status(user)
        assert status['collector_state'] == 'error' and status['code'] == 'QUOTE_RUNTIME_UNAVAILABLE'
        assert status['collector_active'] is False and status['revision'] == revision
        with QuoteFileLease(control.runtime_directory / 'collector.lock'):
            assert snapshot(tmp_path) == before

    asyncio.run(exercise())


def test_missing_recovery_classifier_reports_runtime_and_releases_real_lease(monkeypatch, tmp_path):
    from server.quote_credentials import QuoteFileLease, save_quote

    attempts = []
    async def end_session(values, update):
        attempts.append(1)
        raise ConnectionError('synthetic transient error')

    control = QuoteControl(directory=tmp_path, reader=object(), session=end_session,
                           db_check=lambda: {'ok': True})
    save_quote({'account':'test-market-user', 'password':'test-market-value',
                'sid':'fixture-session', 'device_id':'fixture-device'}, tmp_path)
    before = snapshot(tmp_path)
    reject_collector(monkeypatch)

    async def exercise():
        revision = control.status('test-operator')['revision']
        await control.start('test-operator', {'expected_revision': revision})
        await asyncio.wait_for(control._task, 2)
        state = control.status('test-operator')
        assert state['code'] == 'QUOTE_RUNTIME_UNAVAILABLE' and state['collector_state'] == 'error'
        assert state['collector_active'] is False and attempts == [1]
        with QuoteFileLease(control.runtime_directory / 'collector.lock'):
            assert snapshot(tmp_path) == before

    asyncio.run(exercise())

"""2026-11-30 review fixes: feed supervisors keep retrying, reset backoff, and keep blocking I/O off the loop."""
import asyncio
import threading
from types import SimpleNamespace
import time

import pytest

import server.quote_control as control_module
from server import qt_credentials as creds
from server.collector_supervisor import RetryBackoff
from server.qt_control import QtControl
from server.quote_control import QuoteControl
from server.quote_credentials import save_quote, snapshot
from collector.qtrade_fix import FixAuthenticationError

VALUES = dict(account='synthetic-A', password='synthetic-A-only', cookie='sid=synthetic-A', sid='synthetic-A',
              device_id='synthetic-device')


def test_retry_backoff_moves_to_slow_cadence_and_resets():
    backoff = RetryBackoff((5, 10, 30), fast_attempts=3, slow_delay=300)
    assert [backoff.failure() for _ in range(6)] == [5, 10, 30, 300, 300, 300] and backoff.slow
    backoff.reset()
    assert backoff.failure() == 5 and not backoff.slow
    plain = RetryBackoff((1, 2))
    assert [plain.failure() for _ in range(4)] == [1, 2, 2, 2]


def test_innodealing_connection_failures_keep_retrying_every_five_minutes(tmp_path, monkeypatch):
    save_quote(VALUES, tmp_path)
    now = [1000.0]
    sleeps = []
    original = asyncio.sleep

    async def advance(delay, **_):
        sleeps.append(delay)
        now[0] += delay
        await original(0)
    monkeypatch.setattr(asyncio, 'sleep', advance)
    monkeypatch.setattr(control_module, 'time', SimpleNamespace(monotonic=lambda: now[0], time=time.time))
    sessions = []

    async def session(values, update):
        sessions.append(1)
        if len(sessions) == 7:
            raise asyncio.CancelledError()
        raise ConnectionError('synthetic network down')
    control = QuoteControl(directory=tmp_path, reader=object(), session=session,
                           login=lambda *a: pytest.fail('network failure is not an auth rejection'))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(control._supervise(snapshot(tmp_path)))
    assert sleeps == [5, 10, 30, 300, 300, 300]
    status = control.status('x')
    assert status['code'] == 'QUOTE_CONNECTION_FAILED' and '每5分钟' in status['note']


def test_innodealing_login_rejection_still_stops(tmp_path):
    from collector.qb_login import QuoteLoginError
    import httpx
    save_quote(VALUES, tmp_path)

    async def session(values, update):
        request = httpx.Request('GET', 'https://synthetic.invalid')
        raise httpx.HTTPStatusError('denied', request=request, response=httpx.Response(401, request=request))

    def login(*args):
        raise QuoteLoginError('synthetic rejected password')
    control = QuoteControl(directory=tmp_path, reader=object(), session=session, login=login)
    asyncio.run(asyncio.wait_for(control._supervise(snapshot(tmp_path)), 5))
    assert control.status('x')['collector_state'] == 'auth_failed'


class ScriptedSession:
    """Minimal FIX session double: each run() plays one scripted outcome."""
    script = []

    def __init__(self, cfg, receive, update):
        self.update = update

    async def run(self, probe=False):
        outcome = ScriptedSession.script.pop(0)
        if outcome == 'stream':
            self.update(state='streaming')
            raise OSError('synthetic disconnect after streaming')
        raise outcome


def fix_settings(**changes):
    return {**creds.DEFAULTS, 'host': 'qt.invalid', 'port': 9443, 'username': 'synthetic-login',
            'password': 'synthetic-password', 'sender_comp_id': 'TEST', 'target_comp_id': 'QTRADE',
            'transport': 'tcp', 'plaintext_confirmed': True,
            'account_owners': {'qt-alice': 'alice'}, 'enabled': True, **changes}


def run_qt(tmp_path, script, monkeypatch, until):
    ScriptedSession.script = list(script)
    path = tmp_path / 'qt.json'
    creds.write(path, fix_settings(host='127.0.0.1'))
    sleeps, observed = [], []
    original = asyncio.sleep

    async def record(delay, **_):
        sleeps.append(delay)
        await original(0)
    control = QtControl(path, tmp_path / 'state', session_factory=ScriptedSession, retry_delays=(5, 10, 30, 60))

    async def run():
        await control.startup()
        monkeypatch.setattr(asyncio, 'sleep', record)
        try:
            deadline = time.monotonic() + 5
            while not until(control) and time.monotonic() < deadline:
                await original(0.01)
            observed.append(control.state)
        finally:
            monkeypatch.setattr(asyncio, 'sleep', original)
            await control.shutdown()
    asyncio.run(run())
    return observed[0], control, sleeps


def test_qt_unknown_failure_retries_instead_of_stopping(tmp_path, monkeypatch, caplog):
    state, control, sleeps = run_qt(tmp_path, [RuntimeError('synthetic bug'), RuntimeError('synthetic bug'),
                                               FixAuthenticationError('rejected')], monkeypatch,
                                    lambda c: c.state == 'auth_failed')
    assert state == 'auth_failed' and sleeps[:2] == [5, 10]
    assert control.stats['reconnects'] == 2
    assert 'QT FIX session processing failed' in caplog.text


def test_qt_backoff_resets_after_streaming(tmp_path, monkeypatch):
    _, control, sleeps = run_qt(tmp_path, [OSError('a'), OSError('b'), 'stream', OSError('c'),
                                        FixAuthenticationError('stop')], monkeypatch,
                             lambda c: c.state == 'auth_failed')
    assert sleeps[:4] == [5, 10, 5, 10]


def test_qt_save_runs_file_and_sqlite_io_off_the_event_loop(tmp_path, monkeypatch):
    control = QtControl(tmp_path / 'qt.json', tmp_path / 'state')
    threads = []
    original = creds.config_lock

    def recording(path):
        threads.append(threading.get_ident())
        return original(path)
    monkeypatch.setattr(creds, 'config_lock', recording)
    body = {k: v for k, v in fix_settings().items() if k in creds.EDITABLE}

    async def run():
        loop_thread = threading.get_ident()
        await control.save('alice', {**body, 'expected_revision': 'new', 'qt_account_ids': ['qt-alice']})
        return loop_thread
    loop_thread = asyncio.run(run())
    assert threads and all(thread != loop_thread for thread in threads)

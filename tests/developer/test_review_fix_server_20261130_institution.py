"""2026-11-30 review fixes: gateway targets, tick locking, failure logging, credential copies."""
import asyncio
import json
import logging
import threading

import pytest

from relay.file_gateway import FileGatewayError
from relay.gateway_paths import DIRECTORY_PATH
from server import quote_credentials as credentials
from server import qt_credentials as qt_creds
from server.qt_control import QtControl
from tests.institution_test_support import selection, BASE, OWNER

YAML_FREE = ''


def status(s):
    return s['api'].get('/api/im/mq-config').json()['data']


def body(s, **changes):
    return {'base_url': BASE, 'config_yaml': YAML_FREE, 'expected_revision': status(s)['revision'], **changes}


@pytest.mark.parametrize('base', ['https://127.0.0.1:8443', 'https://localhost', 'https://169.254.169.254',
                                  'https://[::1]:443', 'https://0.0.0.0', 'https://relay.invalid:99999',
                                  'https://user:pass@relay.invalid', 'https://relay.invalid/?next=x'])
@pytest.mark.parametrize('operation', ['test', 'save'])
def test_gateway_target_rejects_local_link_local_and_malformed(selection, base, operation):
    s = selection
    calls = list(s['wire'].calls)
    before = s['connection'].read_bytes()
    if operation == 'test':
        response = s['api'].post('/api/im/mq-config/test', json=body(s, base_url=base))
    else:
        response = s['api'].put('/api/im/mq-config', json=body(s, base_url=base))
    assert response.status_code == 400, response.text
    assert s['wire'].calls == calls and s['connection'].read_bytes() == before


def test_gateway_target_allowlist_or_current_host_admits_local_gateway(selection):
    s = selection
    runtime = s['runtime']
    with pytest.raises(ValueError):
        runtime._check_target('https://127.0.0.1:8443')
    s['monkeypatch'].setenv('XUNJIA_INSTITUTION_ALLOWED_HOSTS', '127.0.0.1')
    runtime._check_target('https://127.0.0.1:8443')
    s['monkeypatch'].delenv('XUNJIA_INSTITUTION_ALLOWED_HOSTS')
    s['monkeypatch'].setitem(runtime.config, 'base_url', 'https://127.0.0.1:9000')
    runtime._check_target('https://127.0.0.1:8443')
    runtime._check_target(BASE)


def test_tick_runs_gateway_io_without_holding_runtime_lock(selection, monkeypatch):
    s = selection
    runtime = s['runtime']
    entered, release = threading.Event(), threading.Event()
    original = runtime.directory.consume

    def slow(client, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(client, **kwargs)
    monkeypatch.setattr(runtime.directory, 'consume', slow)
    worker = threading.Thread(target=runtime.tick)
    worker.start()
    try:
        assert entered.wait(5)
        acquired = runtime._lock.acquire(timeout=1)
        assert acquired, 'selection/dispatch must not wait for gateway downloads'
        runtime._lock.release()
    finally:
        release.set()
        worker.join(10)


def test_gateway_failures_are_logged_redacted_and_cleared_on_success(selection, monkeypatch, caplog):
    s = selection
    runtime = s['runtime']
    original = runtime.directory.consume
    failing = [True]

    def consume(client, **kwargs):
        if failing[0] and client.path == DIRECTORY_PATH:
            error = FileGatewayError('FILE_GATEWAY_UNAVAILABLE')
            error.args = ('FILE_GATEWAY_UNAVAILABLE https://secret-endpoint.invalid?token=leak',)
            raise error
        return original(client, **kwargs)
    monkeypatch.setattr(runtime.directory, 'consume', consume)
    caplog.set_level(logging.INFO, logger='server.institution_runtime')
    runtime.tick()
    assert runtime.errors[DIRECTORY_PATH]
    failures = [r for r in caplog.records if r.levelno >= logging.ERROR and DIRECTORY_PATH in r.getMessage()]
    assert len(failures) == 1
    assert 'secret-endpoint' not in caplog.text and 'leak' not in caplog.text
    runtime.tick()
    assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1, 'unchanged failure is logged once'
    failing[0] = False
    runtime.tick()
    assert DIRECTORY_PATH not in runtime.errors


def test_replaced_connection_leaves_only_current_generated_auth_file(selection):
    s = selection
    s['monkeypatch'].setenv('XUNJIA_DIFY_MAINTAINERS', OWNER)
    folder = s['connection'].parent
    for base in ('https://first.invalid', 'https://second.invalid'):
        response = s['api'].put('/api/im/mq-config', json=body(s, base_url=base, config_yaml=json.dumps({'key':s['auth'].key,'sm4_key':s['auth'].sm4_key.decode('utf8')})))
        assert response.status_code == 200, response.text
    generated = sorted(p.name for p in folder.glob('institution-auth-*.yaml'))
    current = json.loads(s['connection'].read_text())['auth_file']
    assert generated == [current]
    assert s['runtime'].auth == s['auth']


def identity(account):
    return {'account': account, 'password': account + '-password', 'cookie': 'sid=' + account,
            'sid': account, 'device_id': account + '-device'}


def test_quote_credential_save_discards_retired_candidate_copies(tmp_path):
    credentials.save_quote(identity('synthetic-old'), tmp_path)
    candidate = tmp_path / 'credentials.json'
    candidate.write_text(json.dumps({'values': identity('synthetic-old'), 'revision': 'a' * 32}))
    candidate.chmod(0o600)
    credentials.save_quote(identity('synthetic-new'), tmp_path)
    runtime = credentials.resolve_runtime_directory(tmp_path)
    assert not list(runtime.glob('retired-credentials-*.json'))
    assert not (runtime / 'credential-transaction.json').exists()
    assert 'synthetic-old-password' not in ''.join(p.read_text(errors='ignore') for p in runtime.iterdir() if p.is_file())


def test_committed_journal_no_longer_holds_previous_secrets(tmp_path, monkeypatch):
    import os
    credentials.save_quote(identity('synthetic-old'), tmp_path)
    revision = credentials.public_view(tmp_path)['revision']
    runtime = credentials.resolve_runtime_directory(tmp_path)
    original = os.replace
    captured = []

    def replace(source, destination, *args, **kwargs):
        if str(destination).endswith('credential-transaction.json'):
            captured.append(json.loads(open(source).read()))
        return original(source, destination, *args, **kwargs)
    monkeypatch.setattr(os, 'replace', replace)
    credentials.save_quote(identity('synthetic-new'), tmp_path, expected_revision=revision)
    committed = [record for record in captured if record['phase'] == 'COMMITTED']
    assert committed and all(image is None for image in committed[0]['old'].values())
    assert credentials.snapshot(tmp_path) == identity('synthetic-new')


def test_replacing_retired_qt_configuration_never_creates_a_secret_backup(tmp_path):
    path = tmp_path / 'qt.json'
    path.write_text(json.dumps({'enabled': False, 'source_id': 'qtrade', 'account_owners': {}, 'timezone': 'Asia/Shanghai',
                          'journal_path': str(tmp_path / 'journal.jsonl')}),encoding="utf8")
    path.chmod(0o600)
    control = QtControl(path, tmp_path / 'state')
    fix = {'host': 'qt.invalid', 'port': 9443, 'username': 'synthetic-login', 'password': 'synthetic-password',
           'sender_comp_id': 'TEST', 'target_comp_id': 'QTRADE', 'qt_account_ids': ['qt-alice']}

    async def run():
        first = await control.save('alice', {**fix, 'expected_revision': control.status('alice')['revision']})
        assert not list(tmp_path.glob('qt.json.journal-backup-*'))
        await control.save('alice', {'expected_revision': first['revision'], 'qt_account_ids': []})
    asyncio.run(run())
    assert not list(tmp_path.glob('qt.json.journal-backup-*'))

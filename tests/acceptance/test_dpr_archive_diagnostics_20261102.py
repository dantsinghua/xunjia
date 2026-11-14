"""DPR08/09/10: real retained archive, installer subprocess and dead upload claim."""
import base64
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import select

import pytest

from tests.institution_test_support import build_harness, OWNER
from relay.gateway_paths import CONTRACT
from server.upgrade_control import UpgradeStore
from server.upgrade_diagnostics import event, log_text
from deploy.remote_upgrade import apply_capsule


@pytest.fixture
def archive_site(tmp_path, monkeypatch):
    site = build_harness(tmp_path, monkeypatch)
    content = b'synthetic-retained-file'
    sha = hashlib.sha256(content).hexdigest()
    archive = site['runtime'].archive
    def accept(payload):
        return archive.accept({'workbench_id': 'wb-a', 'account_uid': 'account-a',
                               'payload': {'contract': CONTRACT, **payload}})
    accept({'op': 'media_chunk', 'sha256': sha, 'size': len(content), 'chunks': 1,
            'position': 0, 'data': base64.b64encode(content).decode()})
    accept({'op': 'history', 'items': [{'native_id': 'history-one', 'peer_id': 'peer-a',
        'direction': 'in', 'occurred_at': site['clock'][0], 'text': 'retained text', 'type': 'file',
        'session_kind': 'private', 'media': [{'sha256': sha, 'name': 'one.txt',
            'size': len(content), 'mime': 'text/plain', 'state': 'ready'}]}]})
    yield site, sha, content
    site['stack'].close()


def test_dpr08_offline_current_owner_can_read_retained_history_and_media(archive_site):
    site, sha, content = archive_site
    assert site['api'].get('/api/im/history').status_code == 200
    assert site['api'].get('/api/im/media/' + sha).content == content
    before = len(site['wire'].calls)
    site['advance'](61)
    history = site['api'].get('/api/im/history')
    media = site['api'].get('/api/im/media/' + sha)
    assert history.status_code == 200, history.text
    assert 'retained text' in history.text
    assert media.status_code == 200 and media.content == content
    assert len(site['wire'].calls) == before, 'Local reads must not synchronize or send'


def test_dpr08_corrupt_media_is_not_returned_offline(archive_site):
    site, sha, _ = archive_site
    path = site['runtime'].archive.media('wb-a', 'account-a', sha)
    path.write_bytes(b'corrupted')
    site['advance'](61)
    response = site['api'].get('/api/im/media/' + sha)
    assert response.status_code != 200
    assert b'corrupted' not in response.content


def test_dpr08_switching_current_binding_never_exposes_previous_archive(archive_site):
    site, sha, _ = archive_site
    changed = site['api'].post('/api/im/binding/select', json={
        'workbench_id': 'wb-a', 'account_uid': 'account-b', 'expected_version': 1})
    assert changed.status_code == 200, changed.text
    site['api'].headers['X-Xunjia-Context'] = changed.json()['data']['binding']['context_id']
    site['advance'](61)
    history = site['api'].get('/api/im/history')
    assert history.status_code == 200, history.text
    assert 'retained text' not in history.text
    assert site['api'].get('/api/im/media/' + sha).status_code != 200


def test_dpr08_unauthenticated_archive_reads_are_rejected(archive_site):
    site, sha, _ = archive_site
    site['api'].headers.pop('Authorization', None)
    site['api'].cookies.clear()
    assert site['api'].get('/api/im/history').status_code == 401
    assert site['api'].get('/api/im/media/' + sha).status_code == 401


@pytest.mark.parametrize('kind', ['history', 'media'])
def test_dpr08_binding_switch_during_local_read_fences_the_old_content(archive_site, monkeypatch, kind):
    site, sha, content = archive_site
    archive = site['runtime'].archive
    store = site['app'].state.inquiry.store
    original = archive.page if kind == 'history' else archive.media
    def changing(*args, **kwargs):
        result = original(*args, **kwargs)
        store.bind_account(OWNER, 'account-b', 'wb-a')
        return result
    monkeypatch.setattr(archive, 'page' if kind == 'history' else 'media', changing)
    site['advance'](61)
    response = site['api'].get('/api/im/history' if kind == 'history' else '/api/im/media/' + sha)
    assert response.status_code != 200
    assert 'retained text' not in response.text and content not in response.content


def test_dpr08_changed_institution_identity_denies_offline_archive(archive_site):
    site, sha, _ = archive_site
    site['app'].state.inquiry.store.save_preferences(OWNER, {'relay_institution_id': 'changed-institution'})
    site['advance'](61)
    assert site['api'].get('/api/im/history').status_code != 200
    assert site['api'].get('/api/im/media/' + sha).status_code != 200


@pytest.mark.parametrize('error_name', ['HTTPError', 'OSError', 'RuntimeError'])
def test_dpr09_safe_installer_failure_type_survives_public_diagnostics(tmp_path, error_name):
    prefix = tmp_path / 'site'
    jid = 'a' * 32
    stage = prefix / 'state/upgrade/jobs' / jid
    stage.mkdir(parents=True)
    store = UpgradeStore(prefix / 'state/upgrade')
    with store.db() as db:
        db.execute('INSERT INTO job(id,state,owner,created_at,updated_at) VALUES(?,?,?,?,?)',
                   (jid, 'installing', 'synthetic-owner', 1, 1))
    root = Path(__file__).resolve().parents[2]
    # Execute the exact production CLI failure boundary, injecting only the
    # exception-producing main body. No package build or real installer runs.
    (stage / 'upgrade.py').write_text('''import ast,json,re,sys,urllib.error
from pathlib import Path
root=Path(''' + repr(str(root)) + ''')
sys.path.insert(0,str(root/'deploy'))
tree=ast.parse((root/'deploy/incremental.py').read_text())
boundary=tree.body[-1]
def main():
    print('private-token=never-public',file=sys.stderr)
    if ''' + repr(error_name) + '''=='HTTPError':
        raise urllib.error.HTTPError('https://secret.invalid/private-token',503,'never-public',{},None)
    if ''' + repr(error_name) + '''=='RuntimeError':
        raise RuntimeError('SYNTHETICSECRETNOTCONFIGURED')
    raise OSError('private-token=never-public')
exec(compile(ast.Module(body=[boundary],type_ignores=[]),str(root/'deploy/incremental.py'),'exec'))
''')
    with pytest.raises(ValueError) as failure:
        apply_capsule(stage, None, prefix, apply=True)
    code = str(failure.value)
    event(store, jid, 'installing', code)
    store.update(jid, 'failed', code=code)
    public = log_text(store, jid)
    assert error_name.upper() in code.upper(), code
    assert error_name.upper() in public.upper()
    assert 'installing' in public
    assert 'private-token' not in public and 'never-public' not in public
    assert 'SYNTHETICSECRETNOTCONFIGURED' not in public and 'SYNTHETICSECRETNOTCONFIGURED' not in code


def test_dpr09_untrusted_json_cannot_smuggle_arbitrary_text_as_safe_metadata(tmp_path):
    prefix = tmp_path / 'site'
    jid = 'd' * 32
    store = UpgradeStore(prefix / 'state/upgrade')
    with store.db() as db:
        db.execute('INSERT INTO job(id,state,owner,created_at,updated_at) VALUES(?,?,?,?,?)',
                   (jid, 'failed', 'synthetic-owner', 1, 1))
    stage = store.root / 'jobs' / jid
    stage.mkdir(parents=True)
    unsafe = {key: 'UNREGISTEREDSECRETLITERAL' for key in ('code', 'phase', 'status', 'error_type', 'version')}
    safe = {'code': 'INCREMENTAL_FAILED_OSERROR', 'error_type': 'OSError', 'phase': 'installing'}
    (stage / 'apply.log').write_text('private-token=never-public\n' + json.dumps(unsafe) + '\n' + json.dumps(safe))
    public = log_text(store, jid)
    assert 'UNREGISTEREDSECRETLITERAL' not in public and 'never-public' not in public
    assert 'INCREMENTAL_FAILED_OSERROR' in public and 'OSError' in public and 'installing' in public


def test_dpr10_dead_upload_executor_becomes_unknown_without_resending(tmp_path, monkeypatch):
    prefix = tmp_path / 'site'
    store = UpgradeStore(prefix / 'state/upgrade')
    jid = 'b' * 32
    with store.db() as db:
        db.execute('INSERT INTO job(id,state,owner,created_at,updated_at) VALUES(?,?,?,?,?)',
                   (jid, 'succeeded', 'synthetic-owner', 1, 1))
    child = '''import sys,os
sys.path.insert(0,sys.argv[1])
import deploy.common
from server.upgrade_automation import upload_log
deploy.common.read_env=lambda *a,**k:os._exit(77)
upload_log(sys.argv[2],sys.argv[3])
'''
    root = Path(__file__).resolve().parents[2]
    done = subprocess.run([sys.executable, '-I', '-B', '-c', child, str(root), str(prefix), jid],
                          capture_output=True, text=True, timeout=20)
    assert done.returncode == 77, done.stderr
    first = store.get('log_delivery:' + jid)
    assert first['state'] == 'sending'
    monkeypatch.setattr('relay.file_gateway_connection.connection_client',
                        lambda *a, **kw: pytest.fail('Unknown delivery must not be resent'))
    from server.upgrade_automation import upload_log
    for _ in range(3):
        state = upload_log(prefix, jid)
        assert state['state'] == 'unknown'
        assert state['sha256'] == first['sha256']


def test_dpr10_live_claim_stays_sending_then_becomes_unknown_only_after_executor_exit(tmp_path, monkeypatch):
    prefix = tmp_path / 'site'
    store = UpgradeStore(prefix / 'state/upgrade')
    jid = 'c' * 32
    with store.db() as db:
        db.execute('INSERT INTO job(id,state,owner,created_at,updated_at) VALUES(?,?,?,?,?)',
                   (jid, 'succeeded', 'synthetic-owner', 1, 1))
    child_script = '''import sys,os
sys.path.insert(0,sys.argv[1])
import deploy.common
from server.upgrade_automation import upload_log
def held(*args,**kwargs):
    print('claimed',flush=True)
    sys.stdin.readline()
    os._exit(77)
deploy.common.read_env=held
upload_log(sys.argv[2],sys.argv[3])
'''
    root = Path(__file__).resolve().parents[2]
    child = subprocess.Popen([sys.executable, '-I', '-B', '-c', child_script, str(root), str(prefix), jid],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    from server.upgrade_automation import upload_log
    monkeypatch.setattr('relay.file_gateway_connection.connection_client',
                        lambda *a, **kw: pytest.fail('Existing upload claim cannot trigger network'))
    try:
        assert select.select([child.stdout], [], [], 10)[0], 'Upload claim startup timed out'
        assert child.stdout.readline().strip() == 'claimed'
        assert upload_log(prefix, jid)['state'] == 'sending'
        child.stdin.close()
        child.wait(timeout=10)
        assert child.returncode == 77
        assert upload_log(prefix, jid)['state'] == 'unknown'
    finally:
        if child.poll() is None: child.terminate();child.wait(timeout=3)
        for stream in (child.stdin, child.stdout, child.stderr): stream.close()

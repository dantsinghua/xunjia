"""The supervisor holds the deployment lock while the business identity recovers quotes."""
import base64
import fcntl
import hashlib
import importlib
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[2]
FIELDS = ('account', 'password', 'cookie', 'sid', 'device_id')


@pytest.fixture
def managed(monkeypatch):
    # Only the test's named-user lookup is substituted. The deployed runner and
    # credential code execute in a separate isolated interpreter.
    monkeypatch.syspath_prepend(str(ROOT / 'deploy'))
    manager = importlib.import_module('manager')
    access = importlib.import_module('business_access')
    owner = pwd.getpwnam('nobody') if os.getuid() == 0 else None
    identity = (owner.pw_uid, owner.pw_gid) if owner else (os.getuid(), os.getgid())
    runner = subprocess.run
    calls = []
    with tempfile.TemporaryDirectory(prefix='xj-quote-owner-', dir='/tmp') as tmp:
        prefix = Path(tmp)
        prefix.chmod(0o711)
        release = prefix / 'releases' / 'current-build'
        folder = prefix / 'config' / 'innodealing'
        state = prefix / 'state'
        runtime = state / 'quote' / hashlib.sha256(os.fsencode(folder)).hexdigest()
        source = release / 'app' / 'server'
        for leaf in (source, release / 'venv/bin', folder, runtime, prefix / '.business'):
            leaf.mkdir(parents=True, exist_ok=True)
            for p in (leaf, *leaf.parents):
                if p == prefix:
                    break
                p.chmod(0o755)
        for name in ('__init__', 'quote_credentials', 'quote_deployment', 'upgrade_config_io', 'upgrade_barrier'):
            path = source / (name + '.py')
            shutil.copyfile(ROOT / 'server' / path.name, path)
            path.chmod(0o644)
        (release / 'venv/bin/python').symlink_to(Path(sys.executable).resolve())
        (prefix / 'current').symlink_to(release)
        for alias in ('app', 'venv'):
            (prefix / alias).symlink_to('current/' + alias)
        for path in (folder, runtime):
            path.chmod(0o700)
            if os.getuid() == 0:
                os.chown(path, *identity)
        cfg = prefix / 'config/xunjia.env'
        cfg.write_text(f'QB_CONFIG_DIR={folder}\nXUNJIA_STATE_DIR={state}\n')
        cfg.chmod(0o600)
        ctl = manager.Manager(prefix, prefix, service=SimpleNamespace(active=lambda: False))

        def dispatch(cmd, **options):
            assert cmd[:4] == ['/usr/sbin/runuser', '-u', 'xunjia', '--']
            assert cmd[4:10] == [str(release / 'venv/bin/python'), '-I', '-S', '-B', '-', str(release / 'app')]
            assert list(map(str, cmd[-4:])) == [str(identity[0]), str(identity[1]), str(folder), str(state)]
            with (prefix / '.xunjia-deploy.lock').open('rb') as fd, pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            calls.append(True)
            if owner:
                cmd = [*cmd[:2], owner.pw_name, *cmd[3:]]
            else:
                cmd = cmd[4:]  # The non-root suite already runs as the fixture's file owner.
            return runner(cmd, **options)

        monkeypatch.setattr(access, 'account', lambda: identity)
        monkeypatch.setattr(access.subprocess, 'run', dispatch)
        yield SimpleNamespace(ctl=ctl, error=manager.DeployError, folder=folder, runtime=runtime,
                              owner=identity, calls=calls)


def private_file(path, data, owner):
    path.write_bytes(data)
    path.chmod(0o600)
    if os.getuid() == 0:
        os.chown(path, *owner)


def images(label):
    return {k: {'data': base64.b64encode(f'{label}-{k}\n'.encode()).decode(), 'mode': 0o600} for k in FIELDS}


@pytest.mark.parametrize('phase', ['none', 'PREPARED', 'COMMITTED', 'third', 'busy', 'malformed'])
def test_managed_recovery_uses_the_owned_ledger(managed, phase):
    site = managed
    old, new = images('before'), images('after')
    for n, key in enumerate(FIELDS):
        image = new[key] if phase == 'COMMITTED' or (phase == 'PREPARED' and n == 0) else old[key]
        private_file(site.folder / (key + '.txt'), base64.b64decode(image['data']), site.owner)
    journal = site.runtime / 'credential-transaction.json'
    if phase not in ('none', 'busy'):
        record = dict(version=1, directory=str(site.folder), phase='COMMITTED' if phase == 'COMMITTED' else 'PREPARED',
                      old=dict.fromkeys(FIELDS) if phase == 'COMMITTED' else old, new=new,
                      old_revision='1'*32, new_revision='2'*32)
        private_file(journal, b'{' if phase == 'malformed' else json.dumps(record).encode(), site.owner)
    if phase == 'third':
        private_file(site.folder / 'account.txt', b'unrelated\n', site.owner)
    lock = site.runtime / 'credentials.lock'
    private_file(lock, b'', site.owner)
    def observed():
        return {p: (p.read_bytes(), p.stat().st_uid, p.stat().st_mode) for p in
                (*site.folder.iterdir(), *site.runtime.iterdir())}
    before = observed()
    with site.ctl.lock(), lock.open('rb') as fd:
        if phase == 'busy':
            fcntl.flock(fd, fcntl.LOCK_EX)
        if phase in ('third', 'busy', 'malformed'):
            with pytest.raises(site.error) as exc:
                site.ctl.recover_quote_credentials()
            expected = 'QUOTE_CREDENTIAL_BUSY' if phase == 'busy' else 'QUOTE_CREDENTIAL_RECOVERY_REQUIRED'
            assert exc.value.code == expected and observed() == before
        else:
            result = site.ctl.recover_quote_credentials()
            assert result['phase'] == phase and result['recovered'] == (phase != 'none')
            assert not journal.exists()
            if phase != 'none':
                assert result['revision'] == ('2'*32 if phase == 'COMMITTED' else '1'*32)
            chosen = new if phase == 'COMMITTED' else old
            for key in FIELDS:
                assert (site.folder / (key + '.txt')).read_bytes() == base64.b64decode(chosen[key]['data'])
            assert all(p.stat().st_uid == site.owner[0] and p.stat().st_mode & 0o077 == 0 for p in observed())
            assert site.ctl.recover_quote_credentials() == {**result, 'phase':'none', 'recovered':False}
    assert site.calls


def test_running_service_refuses_recovery_before_launching_child(managed):
    managed.ctl.service.active = lambda: True
    with managed.ctl.lock(), pytest.raises(managed.error) as err:
        managed.ctl.recover_quote_credentials()
    assert err.value.code == 'SERVICE_STOP_NOT_CONFIRMED' and not managed.calls


def test_child_rejects_unexpected_uid_before_opening_state(tmp_path):
    child = ROOT / 'deploy' / 'quote_recovery_runner.py'
    argv = [sys.executable, '-ISB', str(child), str(ROOT), str(os.geteuid()+1), str(os.getegid()),
            str(tmp_path/'config'), str(tmp_path/'state')]
    out = subprocess.run(argv, capture_output=True, text=True)
    assert out.returncode == 2 and json.loads(out.stdout) == {'cause': 'QUOTE_RECOVERY_USER_MISMATCH'}
    assert not list(tmp_path.iterdir())

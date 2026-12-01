"""Signed CLI -> original worker/check subprocess -> original install supervisor.

Only the supervisor launch and installer systemd boundary are synthetic.
"""
import hashlib
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import pytest

from deploy import remote_upgrade as worker
from relay import upgrade_package
from server import upgrade_control
from scripts import install_signed_upgrade as cli
from tests.acceptance.test_remote_upgrade_20261030 import installation, signing, signed, private_file, TARGET


@pytest.fixture
def local_case(installation, tmp_path, monkeypatch):
    case = installation
    target = tmp_path / 'synthetic-target'
    private_file(target / 'VERSION.json', json.dumps({'build_id': TARGET}))
    case.signing.source += ('import json\nprint(' + repr(json.dumps({'build_id': TARGET, 'bundle': str(target),
        'status': 'CHECK_PASSED_NO_SERVICE_CHANGES'})) + ')\n').encode()
    package = private_file(tmp_path / 'signed.zip', signed(case.signing, now=int(time.time())))
    launches = []
    monkeypatch.setattr(upgrade_control.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(upgrade_control.UpgradeControl, 'worker_paths',
                        lambda self: (Path(sys.executable), Path(worker.__file__)))
    def launch(self, store, identity, paths):
        assert store.job(identity)['state'] == 'queued'
        assert store.get('input:' + identity)['kind'] == 'signed_local'
        launches.append(identity)
    monkeypatch.setattr(upgrade_control.UpgradeControl, '_launch_job', launch)
    from relay import file_gateway_connection
    monkeypatch.setattr(file_gateway_connection, 'connection_client', lambda *args, **kwargs:
                        pytest.fail('A local signed job may never touch or consume the remote queue'))
    monkeypatch.setattr('server.upgrade_automation.upload_log', lambda *args:
                        pytest.fail('Local worker must not trigger an unrequested remote log send'))
    return SimpleNamespace(case=case, package=package, target=target, launches=launches)


def test_cli_uses_archived_signed_bytes_and_existing_supervisor_exactly_once(local_case, monkeypatch, capsys):
    data = local_case
    original = data.package.read_bytes()
    assert cli.main(['--prefix', str(data.case.prefix), '--package', str(data.package), '--owner', 'operator']) == 0
    accepted = json.loads(capsys.readouterr().out)
    assert accepted['state'] == 'queued' and accepted['reused'] is False
    identity = accepted['job_id']
    archive = data.case.store.root / 'jobs' / identity / 'package.zip'
    assert archive.read_bytes() == original and archive.stat().st_mode & 0o077 == 0
    assert data.case.store.get('input:' + identity)['sha256'] == hashlib.sha256(original).hexdigest()
    data.package.write_bytes(b'original source changed after acceptance')
    installs = []
    def supervised(prefix, job, python, script, *, timeout, progress):
        assert job == identity and prefix == data.case.prefix
        assert timeout >= 3300
        assert script.name == 'upgrade_subprocess.py'
        stage = archive.parent
        assert (stage / 'upgrade.py').read_bytes() == data.case.signing.source
        installs.append(job)
        private_file(data.case.app / 'VERSION.json', json.dumps({'build_id': TARGET}))
        private_file(stage / 'apply.log', json.dumps({'build_id': TARGET, 'bundle': str(data.target),
            'status': 'UPGRADE_APPLIED_LOCAL_CHECKS_PASSED'}) + '\n')
        return 0
    monkeypatch.setattr(worker, 'run_install', supervised)
    worker.run(data.case.prefix, identity)
    worker.run(data.case.prefix, identity)
    assert data.case.store.job(identity)['state'] == 'succeeded'
    assert installs == data.launches == [identity]
    duplicate = private_file(data.package.with_name('same-package-again.zip'), original)
    cli.main(['--prefix', str(data.case.prefix), '--package', str(duplicate), '--owner', 'operator'])
    repeated = json.loads(capsys.readouterr().out)
    assert repeated['job_id'] == identity and repeated['reused'] is True
    assert installs == data.launches == [identity]


@pytest.mark.parametrize('changed', ['operator', 'site', 'base', 'expiry', 'archived-bytes', 'lost-origin'])
def test_worker_revalidates_queued_local_authority_without_queue_fallback(local_case, monkeypatch, changed):
    data = local_case
    identity = data.case.ctl.submit_signed('operator', data.package)['job_id']
    if changed in ('operator', 'site'):
        config = {**data.case.config}
        if changed == 'operator':
            config['operators'] = ['different-operator']
        else:
            config['site_id'] = 'different-bank'
        private_file(data.case.prefix / 'config/upgrade-channel.json', json.dumps(config))
    elif changed == 'base':
        private_file(data.case.app / 'VERSION.json', json.dumps({'build_id': 'd' * 64}))
    elif changed == 'expiry':
        future = time.time() + 31 * 86400
        monkeypatch.setattr(upgrade_package, 'time', SimpleNamespace(time=lambda: future))
    elif changed == 'archived-bytes':
        private_file(data.case.store.root / 'jobs' / identity / 'package.zip', b'tampered archived bytes')
    else:
        with data.case.store.db() as db:
            db.execute('DELETE FROM setting WHERE key=?', ('input:' + identity,))
    monkeypatch.setattr(worker, 'apply_capsule', lambda *args, **kwargs:
                        pytest.fail('Changed authority or data must fail before check or installation'))
    worker.run(data.case.prefix, identity)
    row = data.case.store.job(identity)
    assert row['state'] == 'failed' and row['code']
    assert data.launches == [identity]

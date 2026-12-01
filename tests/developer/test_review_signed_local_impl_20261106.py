"""Local signed package submission never consumes the remote distribution queue."""
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import pytest

from deploy import remote_upgrade as worker
from server import upgrade_control as control_module
from tests.acceptance.test_remote_upgrade_20261030 import installation, signing, signed, private_file, TARGET


@pytest.fixture
def local(installation, monkeypatch, tmp_path):
    case = installation
    package = tmp_path / 'signed.zip'
    private_file(package, signed(case.signing, now=int(time.time())))
    launched = []
    monkeypatch.setattr(control_module.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(case.ctl, 'worker_paths', lambda: (Path(sys.executable), Path(worker.__file__)))
    monkeypatch.setattr(control_module.subprocess, 'run', lambda argv, **kwargs:
                        launched.append(argv) or SimpleNamespace(returncode=0))
    return case, package, launched


def test_local_submission_requires_root_and_existing_operator(local, monkeypatch):
    case, package, launched = local
    monkeypatch.setattr(control_module.os, 'geteuid', lambda: 1000)
    with pytest.raises(PermissionError, match='ROOT'):
        case.ctl.submit_signed('operator', package)
    monkeypatch.setattr(control_module.os, 'geteuid', lambda: 0)
    with pytest.raises(PermissionError):
        case.ctl.submit_signed('outsider', package)
    assert not launched and case.store.latest() is None


def test_signed_local_submission_persists_private_bytes_and_reuses_same_job(local):
    case, package, launched = local
    expected = package.read_bytes()
    first = case.ctl.submit_signed('operator', package)
    second = case.ctl.submit_signed('operator', package)
    assert first['job_id'] == second['job_id']
    assert len(launched) == 1 and '--job' in launched[0]
    archive = case.store.root / 'jobs' / first['job_id'] / 'package.zip'
    assert archive.read_bytes() == expected and archive.stat().st_mode & 0o077 == 0
    assert case.store.get('input:' + first['job_id'])['kind'] == 'signed_local'
    assert case.store.latest()['state'] == 'queued'


def test_invalid_signature_is_rejected_before_any_job_or_launch(local):
    case, package, launched = local
    package.write_bytes(b'not a signed archive')
    with pytest.raises(ValueError, match='UPGRADE_PACKAGE'):
        case.ctl.submit_signed('operator', package)
    assert not launched and case.store.latest() is None


def test_old_deployed_worker_cannot_silently_consume_queue_for_local_input(local, monkeypatch, tmp_path):
    case, package, launched = local
    old = tmp_path / 'remote_upgrade.py'
    old.write_text('# old worker without local package support\n')
    monkeypatch.setattr(case.ctl, 'worker_paths', lambda: (Path(sys.executable), old))
    with pytest.raises(ValueError, match='LOCAL_WORKER_UNSUPPORTED'):
        case.ctl.submit_signed('operator', package)
    assert not launched and case.store.latest() is None


def test_worker_installs_archived_local_input_once_without_gateway(local, monkeypatch, tmp_path):
    from relay import file_gateway_connection
    case, package, launched = local
    submitted = case.ctl.submit_signed('operator', package)
    package.write_bytes(b'input changed after accepted')
    monkeypatch.setattr(file_gateway_connection, 'connection_client', lambda *args, **kwargs:
                        pytest.fail('Local installation cannot create a gateway client'))
    monkeypatch.setattr('server.upgrade_automation.upload_log', lambda *args:
                        pytest.fail('Local worker must retain local diagnostics without network upload'))
    target = tmp_path / 'verified-target'; target.mkdir()
    (target / 'VERSION.json').write_text(json.dumps({'build_id': TARGET}))
    calls = []
    def apply(stage, base, prefix, *, apply):
        calls.append(apply)
        assert (stage / 'upgrade.py').read_bytes() == case.signing.source
        if apply:
            private_file(case.app / 'VERSION.json', json.dumps({'build_id': TARGET}))
        return {'build_id': TARGET, 'bundle': str(target)}
    monkeypatch.setattr(worker, 'apply_capsule', apply)
    worker.run(case.prefix, submitted['job_id'])
    worker.run(case.prefix, submitted['job_id'])
    assert calls == [False, True] and case.store.latest()['state'] == 'succeeded'


def test_worker_rechecks_archive_hash_before_any_install_or_gateway(local, monkeypatch):
    from relay import file_gateway_connection
    case, package, launched = local
    submitted = case.ctl.submit_signed('operator', package)
    archive = case.store.root / 'jobs' / submitted['job_id'] / 'package.zip'
    archive.write_bytes(b'changed staged bytes')
    monkeypatch.setattr(file_gateway_connection, 'connection_client', lambda *args, **kwargs:
                        pytest.fail('No gateway fallback after local corruption'))
    monkeypatch.setattr(worker, 'apply_capsule', lambda *args, **kwargs: pytest.fail('No unverified execution'))
    worker.run(case.prefix, submitted['job_id'])
    assert case.store.latest()['state'] == 'failed'
    assert case.store.latest()['code'] == 'UPGRADE_LOCAL_PACKAGE_CHANGED'


@pytest.mark.parametrize('fault', ['site', 'expired', 'base', 'writable', 'symlink'])
def test_local_admission_rejects_wrong_trust_or_unsafe_source(local, fault):
    case, package, launched = local
    if fault == 'site':
        private_file(case.prefix / 'config/upgrade-channel.json', json.dumps({**case.config, 'site_id': 'different-site'}))
    elif fault == 'expired':
        private_file(package, signed(case.signing, now=int(time.time())-31*86400))
    elif fault == 'base':
        private_file(case.app / 'VERSION.json', json.dumps({'build_id': 'd' * 64}))
    elif fault == 'writable':
        package.chmod(0o666)
    else:
        link = package.with_name('link.zip'); link.symlink_to(package); package = link
    with pytest.raises(ValueError):
        case.ctl.submit_signed('operator', package)
    assert not launched and case.store.latest() is None


def test_disconnected_submitter_leaves_same_durable_job_for_supervisor(local, monkeypatch):
    from deploy import upgrade_supervisor
    case, package, launched = local
    def disconnected(*args):
        raise SystemExit('synthetic terminal disappeared')
    with monkeypatch.context() as interruption:
        interruption.setattr(case.ctl, '_launch_job', disconnected)
        with pytest.raises(SystemExit):
            case.ctl.submit_signed('operator', package)
    identity = case.store.latest()['id']
    assert case.store.latest()['state'] == 'queued'
    monkeypatch.setattr(upgrade_supervisor, 'unit_status', lambda unit: {'Id': unit, 'LoadState': 'not-found'})
    monkeypatch.setattr(upgrade_supervisor, 'unit_quiescent', lambda *args: True)
    case.ctl.resume()
    assert len(launched) == 1 and launched[0][-1] == identity
    assert case.ctl.submit_signed('operator', package)['job_id'] == identity
    assert len(launched) == 1


def test_missing_local_origin_never_falls_back_to_queue(local, monkeypatch):
    from relay import file_gateway_connection
    case, package, launched = local
    submitted = case.ctl.submit_signed('operator', package)
    with case.store.db() as db:
        db.execute('DELETE FROM setting WHERE key=?', ('input:' + submitted['job_id'],))
    monkeypatch.setattr(file_gateway_connection, 'connection_client', lambda *args, **kwargs:
                        pytest.fail('Lost local provenance cannot authorize remote queue access'))
    worker.run(case.prefix, submitted['job_id'])
    assert case.store.latest()['code'] == 'UPGRADE_LOCAL_INPUT_MISSING'

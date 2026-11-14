"""DPR01/02/07: exact restoration boundary and crash-safe preparation."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from tests.release.test_deployment_contract import dm, bundle, FastManager, FakeService
from tests.acceptance.test_remote_upgrade_20261030 import (
    installation, signing, job, private_file, DownloadGateway, worker_gateway,
)
from server.upgrade_control import UpgradeControl
from deploy import remote_upgrade as worker, upgrade_supervisor as supervisor


def test_dpr01_failed_unit_with_live_writer_cannot_restore_or_delete_target(tmp_path):
    prefix = tmp_path / 'site'
    old, new = prefix / 'releases/old', prefix / 'releases/new'
    old.mkdir(parents=True)
    new.mkdir()
    (prefix / 'current').symlink_to(new)
    private_file(prefix / 'config/xunjia.env', 'XUNJIA_HOST=127.0.0.1\n')
    (new / 'payload').write_text('owned target must survive')
    writes = prefix / 'writes'
    child = subprocess.Popen([sys.executable, '-I', '-B', '-c',
        'import pathlib,sys\np=pathlib.Path(sys.argv[1]);p.write_text("writer-ready\\n")\n'
        'print("ready",flush=True)\n'
        'for line in sys.stdin:\n'
        ' with p.open("a") as f:f.write("still-alive\\n");f.flush()\n'
        ' print("wrote",flush=True)\n', str(writes)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    events = []
    class FailedService:
        def active(self): return False
        def stop(self):
            events.append('stop')
            raise dm.DeployError('SERVICE_CGROUP_NOT_QUIESCENT')
        def start(self): events.append('start')
    try:
        assert child.stdout.readline().strip() == 'ready'
        manager = dm.Manager(prefix, prefix, FailedService())
        manager.validate_release = lambda path: {}
        manager.check_health = lambda *a, **kw: None
        txn = dict(id='new', operation='install', previous=str(old), target=str(new),
                   active_before=True, service_touched=True, switched=True, phase='STARTING')
        try:
            manager.restore(txn)
        except dm.DeployError:
            pass
        child.stdin.write('continue\n');child.stdin.flush()
        assert child.stdout.readline().strip() == 'wrote'
        assert 'start' not in events, 'A live residual writer forbids old-service restart'
        assert (prefix / 'current').resolve() == new, 'Pointer switch needs quiescence first'
        assert (new / 'payload').read_text() == 'owned target must survive'
        assert txn['phase'] != 'ROLLED_BACK'
    finally:
        child.stdin.close()
        try: child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            child.terminate();child.wait(timeout=3)
        child.stdout.close()


@pytest.mark.parametrize('operation', ['install', 'rollback'])
def test_dpr01_initially_inactive_unit_must_prove_quiescence_before_cutover(tmp_path, operation):
    class Service(FakeService):
        blocked = False
        def assert_quiescent(self):
            if self.blocked: raise dm.DeployError('SERVICE_CGROUP_NOT_QUIESCENT')
    prefix = tmp_path / 'site'
    service = Service()
    first = FastManager(bundle(tmp_path, 'a' * 64), prefix, service, timeout=0, poll=0)
    first.install()
    second = FastManager(bundle(tmp_path, 'b' * 64), prefix, service, timeout=0, poll=0)
    if operation == 'rollback': second.install()
    previous = second.current()
    service.blocked = True
    with pytest.raises(dm.DeployError): getattr(second, operation)()
    assert second.current() == previous
    assert 'start' not in service.calls


def test_dpr01_recovery_without_install_transaction_still_stops_residual_writer(tmp_path, monkeypatch):
    from deploy import upgrade_recovery
    prefix = tmp_path / 'site'
    service = FakeService()
    manager = FastManager(bundle(tmp_path, 'a' * 64), prefix, service, timeout=0, poll=0)
    manager.install()
    previous = manager.current()
    baseline = {'release': str(previous), 'bundle': str(manager.bundle), 'build_id': 'a' * 64,
                'active': True, 'config': dm.config_fingerprint(prefix / 'config')}
    def stop(): raise dm.DeployError('SERVICE_CGROUP_NOT_QUIESCENT')
    service.stop = stop
    manager.verify_installed = lambda: pytest.fail('Readiness cannot substitute for quiescence')
    monkeypatch.setattr(upgrade_recovery, 'Manager', lambda *args: manager)
    with pytest.raises(dm.DeployError): upgrade_recovery.recover_job(prefix, 'b' * 32, baseline)
    assert manager.current() == previous
    assert 'start' not in service.calls


def test_dpr02_transient_recovery_retries_same_job_without_download(installation, monkeypatch):
    identity = job(installation, 'installing')
    stage = installation.store.root / 'jobs' / identity
    private_file(stage / 'baseline.json', json.dumps(installation.baseline))
    private_file(stage / 'control-recovery.json', json.dumps({'job_id': identity}))
    baseline = (stage / 'baseline.json').read_bytes()
    calls = []
    def recover(*args):
        calls.append(args)
        if len(calls) == 1: raise dm.DeployError('HEALTH_UNAVAILABLE')
        return {'rollback': 'restored', 'health': 'ready', 'previous_build': 'b' * 64}
    monkeypatch.setattr(supervisor, 'unit_status', lambda unit: {'Id': unit, 'LoadState': 'not-found'})
    monkeypatch.setattr(supervisor, 'unit_quiescent', lambda *args: True)
    monkeypatch.setattr(worker, 'stop_installer', lambda *args: None)
    monkeypatch.setattr(worker, 'recover_job', recover)
    gateway = DownloadGateway(b'never-redownload')
    worker_gateway(monkeypatch, gateway)
    UpgradeControl(installation.prefix).resume()
    first = installation.store.latest()
    assert first['state'] == 'unknown'
    for _ in range(2): UpgradeControl(installation.prefix).resume()
    last = installation.store.latest()
    assert len(calls) == 2, 'Known recovery must resume after a temporary dependency failure'
    assert last['id'] == identity and last['state'] == 'failed'
    assert gateway.downloads == 0
    assert (stage / 'baseline.json').read_bytes() == baseline
    with installation.store.db() as db:
        assert db.execute('SELECT COUNT(*) FROM job').fetchone()[0] == 1
    recovery = installation.store.get('recovery:' + identity)
    assert recovery['attempts'] == 2 and recovery['original_code'] == 'HEALTH_UNAVAILABLE'
    assert recovery['state'] == 'complete'


def test_dpr02_automatic_attempts_are_bounded_but_same_job_explicit_recovery_remains_available(installation, monkeypatch):
    identity = job(installation, 'installing')
    stage = installation.store.root / 'jobs' / identity
    private_file(stage / 'baseline.json', json.dumps(installation.baseline))
    monkeypatch.setattr(supervisor, 'unit_status', lambda unit: {'Id': unit, 'LoadState': 'not-found'})
    monkeypatch.setattr(supervisor, 'unit_quiescent', lambda *args: True)
    monkeypatch.setattr(worker, 'stop_installer', lambda *args: None)
    calls = []
    restored = [False]
    def recover(*args,on_admitted=None):
        if on_admitted is not None:on_admitted()
        calls.append(args)
        if not restored[0]: raise dm.DeployError('HEALTH_UNAVAILABLE')
        return {'rollback': 'restored', 'health': 'ready', 'previous_build': 'b' * 64}
    monkeypatch.setattr(worker, 'recover_job', recover)
    gateway = DownloadGateway(b'never-download')
    worker_gateway(monkeypatch, gateway)
    for _ in range(10): UpgradeControl(installation.prefix).resume()
    assert 1 < len(calls) < 10
    count = len(calls)
    with pytest.raises(ValueError, match='JOB_CHANGED'):
        UpgradeControl(installation.prefix).recover('operator','f' * 32)
    assert len(calls) == count
    restored[0] = True
    UpgradeControl(installation.prefix).recover('operator',identity)
    assert len(calls)==count
    assert installation.store.get('recovery:'+identity)['manual_request']['state']=='pending'
    UpgradeControl(installation.prefix).resume()
    assert len(calls) == count + 1
    assert installation.store.latest()['id'] == identity
    assert installation.store.latest()['state'] == 'failed'
    assert gateway.downloads == 0


@pytest.mark.parametrize('breakpoint', ['venv', 'pip', 'ready', 'staging'])
def test_dpr07_owned_preparation_crash_resumes_without_manual_cleanup(tmp_path, monkeypatch, breakpoint):
    from deploy import install_upgrade_control as installer
    source = bundle(tmp_path, 'a' * 64)
    prefix = tmp_path / 'installed'
    script = '''import os,sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,sys.argv[1])
from deploy import install_upgrade_control as m
source,prefix,point=Path(sys.argv[2]),Path(sys.argv[3]),sys.argv[4]
original_json=m.atomic_json
original_read=Path.read_bytes
def run(argv,**kwargs):
    if argv[1:3]==['-m','venv']:
        python=Path(argv[3])/'bin/python';python.parent.mkdir(parents=True);python.symlink_to(sys.executable)
        if point=='venv':os._exit(73)
    elif 'install' in argv and point=='pip':os._exit(73)
    return ''
def save(path,value):
    if path.name=='venv-ready.json' and point=='ready':os._exit(73)
    return original_json(path,value)
def read(path):
    if point=='staging' and path.name=='VERSION.json' and (prefix/'control/releases'/('a'*64+'.preparing')).exists():os._exit(73)
    return original_read(path)
with patch.object(m.Manager,'python_base',lambda self:Path(sys.executable)),patch.object(m,'run',run),patch.object(m,'atomic_json',save),patch.object(Path,'read_bytes',read):
    m.prepare_runtime(source,prefix,'a'*64)
'''
    root = Path(__file__).resolve().parents[2]
    done = subprocess.run([sys.executable, '-I', '-B', '-c', script, str(root), str(source),
                           str(prefix), breakpoint], capture_output=True, text=True, timeout=30)
    assert done.returncode == 73, done.stderr
    calls = []
    def run(argv, **kwargs):
        calls.append(argv)
        if argv[1:3] == ['-m', 'venv']:
            python = Path(argv[3]) / 'bin/python'
            python.parent.mkdir(parents=True, exist_ok=True)
            if not python.exists(): python.symlink_to(sys.executable)
        return ''
    monkeypatch.setattr(installer.Manager, 'python_base', lambda self: Path(sys.executable))
    monkeypatch.setattr(installer, 'run', run)
    control, runtime = installer.prepare_runtime(source, prefix, 'a' * 64)
    assert (control / 'venv-ready.json').is_file()
    assert (runtime / 'VERSION.json').read_bytes() == (source / 'VERSION.json').read_bytes()
    assert not (control / 'releases' / ('a' * 64 + '.preparing')).exists()
    assert all(argv[0] != 'systemctl' for argv in calls)
    assert installer.prepare_runtime(source, prefix, 'a' * 64) == (control, runtime)


@pytest.mark.parametrize('resource', ['venv', 'staging'])
def test_dpr07_unowned_preparation_path_cannot_be_deleted_or_adopted(tmp_path, monkeypatch, resource):
    from deploy import install_upgrade_control as installer
    source = bundle(tmp_path, 'a' * 64)
    prefix = tmp_path / 'installed'
    path = prefix / 'control' / ('venv' if resource == 'venv' else 'releases/' + 'a' * 64 + '.preparing')
    path.mkdir(parents=True)
    sentinel = path / 'unowned-content'
    sentinel.write_text('Unrelated operator data must survive')
    monkeypatch.setattr(installer, 'run', lambda *a, **kw: pytest.fail('Unowned paths cannot execute commands'))
    with pytest.raises(installer.DeployError): installer.prepare_runtime(source, prefix, 'a' * 64)
    assert sentinel.read_text() == 'Unrelated operator data must survive'

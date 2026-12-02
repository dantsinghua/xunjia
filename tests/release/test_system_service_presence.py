"""A zero systemctl exit in a chroot is not proof that a loaded unit is active."""
from deploy.manager import DeployError
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'deploy'))
import manager as dm
from test_deployment_contract import FastManager, bundle


class SystemctlBoundary:
    """Only the OS boundary is synthetic; use the real service/transaction logic."""
    def __init__(self, prefix, *, load_state='loaded\n', load_exit=0, active=True, child_remains=False):
        self.prefix = prefix
        self.load_state, self.load_exit = load_state, load_exit
        self.running = active
        self.calls, self.generation = [], 0
        self.status_overrides = {}
        self.child_remains = child_remains
        self.unit = 'xunjia-agent-presence-test.service'
        self.cgroup = prefix.parent/'presence-cgroup'
        (self.cgroup/'system.slice'/self.unit).mkdir(parents=True)
        (self.cgroup/'cgroup.controllers').write_text('cpu memory\n')
        self.events = self.cgroup/'system.slice'/self.unit/'cgroup.events'
        self.events.write_text('populated '+str(int(active))+'\n')

    def run(self, command, **kwargs):
        assert Path(command[0]).name == 'systemctl', command
        assert self.unit in command, command
        self.calls.append(list(command))
        action = command[1]
        stdout, stderr, code = '', '', 0
        if action == 'show':
            if '--property=LoadState' in command:
                stdout, code = self.load_state, self.load_exit
                if not stdout:
                    stderr = 'Running in chroot, ignoring request: show\n'
            elif '--property=ActiveState' in command:
                stdout = 'active\n' if self.running else 'inactive\n'
            elif '--property=ExecStart' in command:
                stdout = str(self.prefix/'app/deploy/start.sh')+'\n'
            elif '--property=MainPID' in command:
                stdout = '4242\n' if self.running else '0\n'
            elif command == ['/usr/bin/systemctl', 'show', self.unit]:
                values = {'Id':self.unit,'Names':self.unit,'LoadState':self.load_state.strip(),
                          'ActiveState':'active' if self.running else 'inactive',
                          'MainPID':'4242' if self.running else '0','ControlPID':'0',
                          'ControlGroup':'/system.slice/'+self.unit,
                          'ExecStart':str(self.prefix/'app/deploy/start.sh')}
                values.update(self.status_overrides)
                stdout = '\n'.join(key+'='+value for key,value in values.items())+'\n'
            else:
                if '--property=User' in command:
                    stdout = self.status_overrides.get('User', 'xunjia') + '\n'
                else:
                    raise AssertionError(command)
        elif action == 'is-active':
            code = 0 if self.running else 3
            if self.load_state != 'loaded\n':
                # Match the real systemd 243 chroot response, including exit 0.
                code, stderr = 0, 'Running in chroot, ignoring request: is-active\n'
        elif action == 'stop':
            self.running = False
            self.events.write_text('populated '+str(int(self.child_remains))+'\n')
        elif action == 'start':
            self.running = True
            self.generation += 1
            self.events.write_text('populated 1\n')
        else:
            raise AssertionError(command)
        return subprocess.CompletedProcess(command, code, stdout, stderr)

    @property
    def mutations(self):
        return [command[1] for command in self.calls if command[1] in ('start', 'stop')]


def system_service(monkeypatch, prefix, *, load_state='loaded\n', load_exit=0, active=True, available=True, child_remains=False):
    boundary = SystemctlBoundary(prefix, load_state=load_state, load_exit=load_exit, active=active, child_remains=child_remains)
    import upgrade_supervisor
    monkeypatch.setattr(upgrade_supervisor, 'Path',
                        lambda value,*parts: boundary.cgroup if value=='/sys/fs/cgroup' else Path(value,*parts))
    original_which = dm.shutil.which
    monkeypatch.setattr(dm.shutil, 'which', lambda name: ('/synthetic/systemctl' if available else None)
                        if name == 'systemctl' else original_which(name))
    monkeypatch.setattr(dm.subprocess, 'run', boundary.run)
    return dm.SystemService('xunjia-agent-presence-test.service', prefix), boundary


@pytest.mark.parametrize('load_state,load_exit', [('', 0), ('not-found\n', 0), ('masked\n', 0), ('loaded\n', 1)])
def test_nonloaded_or_failed_unit_lookup_is_not_active_despite_zero_is_active(monkeypatch, tmp_path, load_state, load_exit):
    service, boundary = system_service(monkeypatch, tmp_path/'site', load_state=load_state, load_exit=load_exit)
    if load_exit==0 and load_state.strip()=='not-found':
        assert service.exists() is False
        assert service.active() is False, 'is-active exit 0 must not override an absent/unloaded unit'
    else:
        for check in (service.exists,service.active):
            with pytest.raises(DeployError,match='SERVICE_LOAD_STATE_UNPROVEN'):
                check()
    assert boundary.mutations == []


def test_first_install_with_absent_unit_and_proven_empty_cgroup_never_starts_or_checks_health(monkeypatch, tmp_path):
    prefix = tmp_path/'site'
    service, boundary = system_service(monkeypatch, prefix, load_state='not-found\n', active=False)
    manager = FastManager(bundle(tmp_path), prefix, service, timeout=0, poll=0)
    health_calls = []
    def unavailable(url):
        health_calls.append(url)
        raise dm.DeployError('HEALTH_UNAVAILABLE')
    monkeypatch.setattr(dm, 'read_health', unavailable)
    result = manager.install()
    assert result['status'] == 'installed_stopped'
    assert manager.current() is not None
    records = [json.loads(path.read_text()) for path in (prefix/'deployments').glob('*.json')]
    assert len(records) == 1
    assert records[0]['phase'] == 'COMMITTED' and records[0]['active_before'] is False
    assert records[0]['previous'] is None
    # The journal may mark entry into the stop/quiescence phase; actual service
    # mutation is proved by the OS boundary, not this conservative marker.
    assert boundary.mutations == [] and health_calls == []
    assert boundary.events.read_text()=='populated 0\n'


@pytest.mark.parametrize('load_state',['','not-found\n','masked\n'])
def test_nonloaded_unit_with_visible_writer_never_counts_as_stopped_install(monkeypatch,tmp_path,load_state):
    prefix=tmp_path/'site'
    service,boundary=system_service(monkeypatch,prefix,load_state=load_state,active=True,child_remains=True)
    manager=FastManager(bundle(tmp_path),prefix,service,timeout=0,poll=0)
    monkeypatch.setattr(dm,'read_health',lambda *args:pytest.fail('No healthy installation can be claimed'))
    with pytest.raises(dm.DeployError):manager.install()
    assert manager.current() is None
    assert 'start' not in boundary.mutations
    assert boundary.events.read_text()=='populated 1\n'


@pytest.mark.parametrize('active', [False, True])
def test_loaded_unit_preserves_stopped_install_or_running_restart_and_health(monkeypatch, tmp_path, active):
    prefix = tmp_path/'site'
    service, boundary = system_service(monkeypatch, prefix, active=active)
    manager = FastManager(bundle(tmp_path), prefix, service, timeout=0, poll=0)
    health_calls = []
    def healthy(url):
        health_calls.append(url)
        current = manager.current()
        metadata = json.loads((current/'RELEASE.json').read_text()) if current else {}
        return {'service': 'xunjia', 'ready': True, 'build_id': metadata.get('build_id'),
                'release_id': metadata.get('release_id'), 'pid': 4242,
                'boot_id': 'synthetic-boot-'+str(boundary.generation)}
    monkeypatch.setattr(dm, 'read_health', healthy)
    assert service.active() is active
    result = manager.install()
    assert result['status'] == ('running_verified' if active else 'installed_stopped')
    assert boundary.mutations == (['stop', 'start'] if active else [])
    assert len(health_calls) == (2 if active else 0)
    transaction = json.loads(next((prefix/'deployments').glob('*.json')).read_text())
    assert transaction['phase'] == 'COMMITTED' and transaction['active_before'] is active
    full_status = ['/usr/bin/systemctl','show',service.name]
    assert boundary.calls.count(full_status) == (2 if active else 1)
    if not active:assert boundary.events.read_text()=='populated 0\n'


@pytest.mark.parametrize('field,value',[
    ('Id','unrelated.service'),('Names','xunjia-agent-presence-test.service unrelated.service'),
    ('ControlGroup','/system.slice/unrelated.service'),
])
def test_stop_refuses_unproven_identity_before_service_mutation(monkeypatch,tmp_path,field,value):
    service,boundary=system_service(monkeypatch,tmp_path/'site')
    boundary.status_overrides[field]=value
    with pytest.raises(dm.DeployError,match='SERVICE_IDENTITY_UNPROVEN'):service.stop()
    assert boundary.mutations==[] and boundary.running


def test_successful_stop_and_zero_main_pid_do_not_hide_remaining_cgroup_children(monkeypatch,tmp_path):
    service,boundary=system_service(monkeypatch,tmp_path/'site',child_remains=True)
    with pytest.raises(dm.DeployError,match='SERVICE_STOP_NOT_CONFIRMED'):service.stop()
    assert boundary.mutations==['stop'] and not boundary.running
    assert boundary.events.read_text()=='populated 1\n'


def test_no_systemctl_is_inactive_and_install_uses_no_system_command(monkeypatch, tmp_path):
    prefix = tmp_path/'site'
    service, boundary = system_service(monkeypatch, prefix, available=False, active=False)
    manager = FastManager(bundle(tmp_path), prefix, service, timeout=0, poll=0)
    assert service.active() is False
    result = manager.install()
    assert result['status'] == 'installed_stopped'
    assert boundary.calls == []


@pytest.mark.parametrize('missing',['systemctl','cgroup-status','unit-identity'])
def test_managed_release_never_uses_fresh_prefix_exception_without_quiescence(monkeypatch,tmp_path,missing):
    prefix=tmp_path/'site'
    service,boundary=system_service(monkeypatch,prefix,active=False)
    first=FastManager(bundle(tmp_path,'first'),prefix,service,timeout=0,poll=0)
    first.install();old=first.current()
    boundary.calls.clear()
    if missing=='systemctl':
        original_which=dm.shutil.which
        monkeypatch.setattr(dm.shutil,'which',lambda name:None if name=='systemctl' else original_which(name))
        def unavailable(*args,**kwargs):raise FileNotFoundError('synthetic missing systemctl')
        monkeypatch.setattr(dm.subprocess,'run',unavailable)
    elif missing=='cgroup-status':boundary.events.unlink()
    else:boundary.status_overrides['Id']='unrelated.service'
    changed=FastManager(bundle(tmp_path,'second'),prefix,service,timeout=0,poll=0)
    with pytest.raises(dm.DeployError):changed.install()
    assert changed.current()==old
    assert 'start' not in boundary.mutations


def test_legacy_business_trace_without_systemctl_cannot_use_empty_prefix_exception(monkeypatch,tmp_path):
    prefix=tmp_path/'site'
    legacy=prefix/'app/server/app.py';legacy.parent.mkdir(parents=True)
    legacy.write_text('# pre-existing business source must remain untouched\n')
    before=legacy.read_bytes()
    service,boundary=system_service(monkeypatch,prefix,available=False,active=False)
    manager=FastManager(bundle(tmp_path),prefix,service,timeout=0,poll=0)
    with pytest.raises(dm.DeployError,match='SERVICE_STOP_NOT_CONFIRMED'):manager.install()
    assert legacy.read_bytes()==before and manager.current() is None
    assert not (prefix/'deployments').exists()
    assert boundary.calls==[]

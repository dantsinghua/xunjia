"""Exact installer identity and real fixture cgroup files, without host mutations."""
from pathlib import Path
import pytest
from deploy import upgrade_supervisor as supervisor

JOB='c'*32
UNIT='xunjia-upgrade-apply-'+JOB+'.service'


def status(prefix):
    return {'Id':UNIT,'Names':UNIT,'LoadState':'loaded','ActiveState':'inactive','MainPID':'0','ControlPID':'0',
        'ControlGroup':'/system.slice/'+UNIT,
        'ExecStart':f'{prefix}/venv/bin/python -I -B {prefix}/state/upgrade/jobs/{JOB}/upgrade_subprocess.py --prefix {prefix} --job {JOB}'}


@pytest.mark.parametrize('field,value',[
    ('Id','other.service'),('Names',UNIT+' alias.service'),('ControlGroup','/system.slice/other.service'),
    ('ExecStart','/usr/bin/python /foreign/upgrade_subprocess.py --prefix /foreign --job '+JOB),
])
def test_wrong_unit_alias_cgroup_or_prefix_never_reaches_stop(tmp_path,monkeypatch,field,value):
    record=status(tmp_path);record[field]=value
    monkeypatch.setattr(supervisor,'unit_status',lambda unit:record)
    monkeypatch.setattr(supervisor.subprocess,'run',lambda *a,**k:pytest.fail('Identity mismatch reached service mutation'))
    with pytest.raises(supervisor.InstallerNotStopped):supervisor.stop_installer(UNIT,tmp_path)


@pytest.mark.parametrize('mode',['v1','v2'])
@pytest.mark.parametrize('populated',[False,True])
def test_zero_main_pid_is_insufficient_until_cgroup_has_no_tasks(tmp_path,monkeypatch,mode,populated):
    root=tmp_path/'cgroup';group=root/'system.slice'/UNIT;group.mkdir(parents=True)
    info=tmp_path/'mountinfo'
    if mode=='v2':
        (root/'cgroup.controllers').write_text('cpu memory\n')
        (group/'cgroup.events').write_text('populated '+str(int(populated))+'\n')
    else:
        info.write_text(f'22 20 0:1 / {root} rw - cgroup cgroup rw,name=systemd\n')
        (group/'tasks').write_text('')
        child=group/'child';child.mkdir();(child/'tasks').write_text('12345\n' if populated else '')
    def path(value,*parts):
        if value=='/sys/fs/cgroup':return root
        if value=='/proc/self/mountinfo':return info
        return Path(value,*parts)
    monkeypatch.setattr(supervisor,'Path',path)
    assert supervisor.unit_quiescent(UNIT,status(tmp_path)) is (not populated)


def test_missing_cgroup_events_cannot_confirm_installer_stopped(tmp_path,monkeypatch):
    root=tmp_path/'cgroup';(root/'system.slice'/UNIT).mkdir(parents=True)
    (root/'cgroup.controllers').write_text('cpu\n')
    monkeypatch.setattr(supervisor,'Path',lambda value:root if value=='/sys/fs/cgroup' else Path(value))
    with pytest.raises(supervisor.InstallerNotStopped,match='STATUS_UNAVAILABLE'):
        supervisor.unit_quiescent(UNIT,status(tmp_path))

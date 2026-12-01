"""Full/fresh control lifecycle, real local files with synthetic OS/HTTP seams."""
import json
from pathlib import Path
from types import SimpleNamespace
import urllib.error

import pytest
from deploy import install_upgrade_control as control
from tests.developer.test_fresh_install_impl import fixture, apply as fresh_apply

ROOT=Path(__file__).resolve().parents[2]
BUILD='a'*64


def activation_case(tmp_path,monkeypatch,*,legacy=True,entry_code=502,business_active=False):
    prefix=tmp_path/'site';root=prefix/'control';runtime=root/'releases'/BUILD
    (runtime/'deploy').mkdir(parents=True)
    (runtime/'deploy/upgrade-recovery.html').write_bytes(b'recovery-page')
    (root/'activation.json').write_text(json.dumps(dict(phase='PREPARED',config_dir=str(tmp_path/'nginx'))))
    bundle=tmp_path/'bundle';(bundle/'deploy').mkdir(parents=True)
    for name in ('nginx-xunjia-map.conf','nginx-xunjia-locations.conf','nginx-xunjia-locations.legacy.conf'):
        (bundle/'deploy'/name).write_bytes((ROOT/'deploy'/name).read_bytes())
    nginx=tmp_path/'nginx';(nginx/'conf.d').mkdir(parents=True)
    (nginx/'nginx.conf').write_text(f'events {{}}\nhttp {{ include {nginx}/conf.d/*.conf;\n}}\n')
    # Keep the existing parser's standalone include contract.
    (nginx/'nginx.conf').write_text(f'events {{}}\nhttp {{\n include {nginx}/conf.d/*.conf;\n}}\n')
    include=f' include {nginx}/xunjia-locations.conf;\n' if legacy else ''
    (nginx/'conf.d/njcb.conf').write_text('server {\n listen 80;\n'+include+' location /api/ { proxy_pass http://127.0.0.1:8000; }\n}\n')
    if legacy:(nginx/'xunjia-locations.conf').write_bytes((ROOT/'deploy/nginx-xunjia-locations.legacy.conf').read_bytes())
    units=tmp_path/'units';units.mkdir();events=[]
    def run(args,**kwargs):
        events.append(args[1])
        if args[1]=='show':
            return '\n'.join([f'Id={control.UNIT}',f'FragmentPath={units/control.UNIT}','ActiveState=active',
                               f'ExecStart={root}/bootstrap.py','MainPID=123'])
        return ''
    monkeypatch.setattr(control,'run',run)
    monkeypatch.setattr(control,'owns_listener',lambda _:True)
    monkeypatch.setattr(control,'probe',lambda *_:events.append('health'))
    monkeypatch.setattr(control.mount_xunjia,'running_nginx',lambda _:Path('/synthetic/nginx'))
    monkeypatch.setattr(control.mount_xunjia,'nginx_run',lambda *args:events.append('nginx-'+args[-1]))
    def http(path,host):
        events.append('GET '+path)
        if path=='/':return 200,b'south-bank'
        if path=='/xunjia/':raise urllib.error.HTTPError('http://synthetic.invalid',entry_code,'synthetic',{},None)
        return 200,b'recovery-page'
    monkeypatch.setattr(control.mount_xunjia,'http_read',http)
    import upgrade_supervisor
    def business_status(unit):
        return dict(Id=unit,Names=unit,LoadState='loaded',ActiveState='active' if business_active else 'inactive',
                    MainPID='123' if business_active else '0',ControlPID='0',
                    ExecStart='{ path='+str(prefix/'app/deploy/start.sh')+' ; argv[]='+str(prefix/'app/deploy/start.sh')+' ; }')
    monkeypatch.setattr(upgrade_supervisor,'unit_status',business_status)
    monkeypatch.setattr(upgrade_supervisor,'unit_quiescent',lambda unit,status:status['MainPID']=='0')
    return SimpleNamespace(prefix=prefix,root=root,runtime=runtime,bundle=bundle,nginx=nginx,units=units,events=events)


@pytest.mark.parametrize('code',[404,502,503,504])
def test_full_stopped_legacy_route_can_mount_recovery_without_live_business(tmp_path,monkeypatch,code):
    case=activation_case(tmp_path,monkeypatch,entry_code=code)
    result=control.activate(case.bundle,case.prefix,case.root,case.runtime,BUILD,case.nginx,case.units,
                            mode='full',business_service='xunjia-agent.service')
    assert result['status']=='CONTROL_READY'
    assert 'GET /xunjia/upgrade-recovery' in case.events
    assert case.events.count('GET /')>=2 and case.events.count('health')>=2
    record=json.loads((case.root/'activation.json').read_text())
    assert record['nginx']['entry_http_status']==code and record['nginx']['install_mode']=='full'


def test_default_running_mode_still_rejects_unavailable_entry(tmp_path,monkeypatch):
    case=activation_case(tmp_path,monkeypatch)
    with pytest.raises(urllib.error.HTTPError):
        control.activate(case.bundle,case.prefix,case.root,case.runtime,BUILD,case.nginx,case.units)
    assert 'nginx-reload' not in case.events


def test_full_mode_does_not_ignore_legacy_entry_error_while_business_runs(tmp_path,monkeypatch):
    case=activation_case(tmp_path,monkeypatch,business_active=True)
    with pytest.raises(urllib.error.HTTPError):
        control.activate(case.bundle,case.prefix,case.root,case.runtime,BUILD,case.nginx,case.units,
                         mode='full',business_service='xunjia-agent.service')
    assert 'nginx-reload' not in case.events


def test_full_new_site_accepts_missing_route_and_verifies_root_and_recovery(tmp_path,monkeypatch):
    case=activation_case(tmp_path,monkeypatch,legacy=False,entry_code=404,business_active=True)
    result=control.activate(case.bundle,case.prefix,case.root,case.runtime,BUILD,case.nginx,case.units,
                            mode='full',business_service='xunjia-agent.service')
    assert result['status']=='CONTROL_READY' and 'GET /xunjia/upgrade-recovery' in case.events


@pytest.mark.parametrize('tamper',['none','metadata','unit','arguments','not-quiescent'])
def test_fresh_checks_and_stops_old_control_before_prefix_isolated(tmp_path,monkeypatch,tamper):
    fresh,manager,_=fixture(tmp_path,monkeypatch)
    root=manager.prefix/'control';runtime=root/'releases'/BUILD
    (runtime/'deploy').mkdir(parents=True);(runtime/'VERSION.json').write_text(json.dumps({'build_id':BUILD}))
    (runtime/'deploy/upgrade_daemon.py').write_text('# synthetic\n')
    (root/'current').symlink_to(runtime,target_is_directory=True)
    (root/'bootstrap.py').write_text('# synthetic\n')
    (root/'installed.json').write_text(json.dumps(dict(build_id=BUILD,prefix=str(manager.prefix),unit=control.UNIT)))
    units=tmp_path/'units';units.mkdir();(units/control.UNIT).write_bytes(control.unit_text(manager.prefix))
    live=[True];reads=[0]
    if tamper=='metadata':(root/'installed.json').write_text('{}')
    if tamper=='unit':(units/control.UNIT).write_text('unrelated unit')
    import install_upgrade_control as installed
    import upgrade_supervisor
    def status(unit):
        assert unit==control.UNIT
        assert (root/'installed.json').exists(), 'Old identity must still exist when checked'
        reads[0]+=1
        executable=str(root/'venv/bin/python');argv=f'{executable} -I -B {root}/bootstrap.py --prefix {manager.prefix}'
        if tamper=='arguments':argv+=' --unreviewed-option'
        return dict(Id=unit,Names=unit,LoadState='loaded',FragmentPath=str(units/unit),DropInPaths='',
            ActiveState='active' if live[0] else 'inactive',MainPID='123' if live[0] else '0',ControlPID='0',
            ExecStart='{ path='+executable+' ; argv[]='+argv+' ; ignore_errors=no ; }',CPUUsageNSec=str(reads[0]))
    monkeypatch.setattr(upgrade_supervisor,'unit_status',status)
    monkeypatch.setattr(upgrade_supervisor,'unit_quiescent',lambda unit,state:state['MainPID']=='0' and tamper!='not-quiescent')
    def stop(args,**kwargs):
        assert args==['/usr/bin/systemctl','stop',control.UNIT]
        assert (root/'installed.json').exists()
        live[0]=False;manager.events.append('control-stop')
    monkeypatch.setattr(installed,'run',stop)
    # Override only the location of the synthetic unit directory, not its checks.
    monkeypatch.setattr(installed,'CONTROL_UNIT_DIR',units,raising=False)
    if tamper!='none':
        with pytest.raises(fresh.DeployError):fresh_apply(fresh,manager)
        assert 'db-apply' not in manager.events and 'install' not in manager.events
        assert (root/'installed.json').exists()
        if tamper!='not-quiescent':assert 'control-stop' not in manager.events
        return
    result=fresh_apply(fresh,manager)
    assert result['status']=='fresh_running_verified'
    assert manager.events.index('control-stop')<manager.events.index('install')<manager.events.index('db-apply')


@pytest.mark.parametrize('code',[401,403,500])
def test_full_mode_never_waives_unapproved_entry_http_errors(tmp_path,monkeypatch,code):
    case=activation_case(tmp_path,monkeypatch,entry_code=code)
    with pytest.raises(urllib.error.HTTPError) as error:
        control.activate(case.bundle,case.prefix,case.root,case.runtime,BUILD,case.nginx,case.units,
                         mode='full',business_service='xunjia-agent.service')
    assert error.value.code==code and 'nginx-reload' not in case.events


def test_full_mode_still_rejects_neighbor_root_change_after_mount(tmp_path,monkeypatch):
    case=activation_case(tmp_path,monkeypatch)
    original=control.mount_xunjia.http_read
    reloaded = False
    nginx_run = control.mount_xunjia.nginx_run
    def track_reload(binary, config, operation):
        nonlocal reloaded
        result = nginx_run(binary, config, operation)
        if operation == "reload":
            reloaded = True
        return result
    monkeypatch.setattr(control.mount_xunjia, "nginx_run", track_reload)
    def changed(path,host):
        if path=='/' and reloaded:
            return 200,b'changed-neighbor'
        return original(path,host)
    monkeypatch.setattr(control.mount_xunjia,'http_read',changed)
    site = case.nginx/'conf.d/njcb.conf'
    before = site.read_bytes()
    with pytest.raises(control.DeployError,match='SOUTH_BANK_ROOT_CHANGED'):
        control.activate(case.bundle,case.prefix,case.root,case.runtime,BUILD,case.nginx,case.units,
                         mode='full',business_service='xunjia-agent.service')
    assert (case.nginx/'conf.d/njcb.conf').read_bytes()==before


@pytest.mark.parametrize('pending',['unknown-job','pending-recovery','operation-lock','incremental-lock'])
def test_fresh_rejects_old_upgrade_work_before_stopping_or_database(tmp_path,monkeypatch,pending):
    import fcntl
    import os
    import upgrade_supervisor
    from server.upgrade_control import UpgradeStore
    fresh,manager,_=fixture(tmp_path,monkeypatch)
    monkeypatch.setattr(upgrade_supervisor,'unit_status',lambda unit:{'Id':unit,'LoadState':'not-found'})
    monkeypatch.setattr(upgrade_supervisor,'unit_quiescent',lambda *_:True)
    store=UpgradeStore(manager.prefix/'state/upgrade')
    with store.db() as db:
        db.execute('INSERT INTO job(id,state,owner,created_at,updated_at) VALUES(?,?,?,?,?)',
                   ('a'*32,'unknown' if pending=='unknown-job' else 'succeeded','operator',1,1))
    if pending=='pending-recovery':store.set('recovery:'+'a'*32,{'state':'pending'})
    fd=None
    if pending.endswith('-lock'):
        path=store.root/'operation.lock' if pending=='operation-lock' else manager.prefix/'.xunjia-incremental.lock'
        fd=os.open(path,os.O_CREAT|os.O_RDWR,0o600);fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    try:
        with pytest.raises(fresh.DeployError):fresh_apply(fresh,manager)
        assert manager.events==[], 'Old upgrade must reject before stopping business/control or moving prefix'
        assert (manager.prefix/'state/old').read_text()=='old-state'
    finally:
        if fd is not None:os.close(fd)

"""Product-owned read-only nginx readiness: asynchronous reload is not readiness.
Real installer/file rollback and real health identity parsing; OS/HTTP seams explicit.
"""
import io
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
import urllib.error

import pytest

from deploy import install_upgrade_control as installer
from tests.acceptance.test_upgrade_control_remediation_20261102 import control_bundle,signing,BUILD,ROOT
from tests.acceptance.test_remote_upgrade_20261030 import private_file,installation,job,DownloadGateway,worker_gateway,signed


def boundary(case,monkeypatch,scenario,*,prefix=None,virtual_time=True):
    import upgrade_supervisor
    if prefix is not None and prefix!=case.prefix:
        shutil.copytree(case.prefix/'control',prefix/'control',symlinks=True)
        case=SimpleNamespace(**{**vars(case),'prefix':prefix})
    root=case.prefix/'control';old=root/'releases'/('a'*64)
    private_file(old/'deploy/upgrade_daemon.py','# prior isolated controller\n')
    (root/'current').symlink_to(old)
    previous={'build_id':'a'*64,'prefix':str(case.prefix),'unit':installer.UNIT}
    private_file(root/'installed.json',json.dumps(previous));private_file(case.units/installer.UNIT,installer.unit_text(case.prefix))
    location=case.nginx/'xunjia-locations.conf';mapping=case.nginx/'conf.d/xunjia-map.conf'
    private_file(location,(ROOT/'deploy/nginx-xunjia-locations.legacy.conf').read_bytes())
    private_file(mapping,(ROOT/'deploy/nginx-xunjia-map.conf').read_bytes())
    before={path:path.read_bytes() for path in (location,mapping,case.nginx/'conf.d/njcb.conf')}
    state={'active':True,'reloaded':False,'attempts':0,'health_after':0,'clock':0.0}
    mutations=[];reads=[];snapshots=[];health=[]
    def status(unit):
        assert unit==installer.UNIT
        return {'Id':unit,'LoadState':'loaded','FragmentPath':str(case.units/unit),'Names':unit,'UnitFileState':'enabled',
            'ActiveState':'active' if state['active'] else 'inactive','MainPID':'123' if state['active'] else '0',
            'ControlPID':'0','ExecStart':str(root/'bootstrap.py')}
    monkeypatch.setattr(upgrade_supervisor,'unit_status',status)
    monkeypatch.setattr(upgrade_supervisor,'unit_quiescent',lambda unit,record:record['MainPID']=='0')
    actual_run=installer.run
    def run(argv,**kwargs):
        if argv[0]!='/usr/bin/systemctl':return actual_run(argv,**kwargs)
        if argv[1]!='show':mutations.append(tuple(argv))
        if argv[1]=='stop':state['active']=False
        if argv[1] in ('start','restart'):state['active']=True
        return '\n'.join(k+'='+v for k,v in status(installer.UNIT).items()) if argv[1]=='show' else ''
    monkeypatch.setattr(installer,'run',run);monkeypatch.setattr(installer,'owns_listener',lambda _:state['active'])
    monkeypatch.setattr(installer.mount_xunjia,'running_nginx',lambda _:Path('/synthetic/nginx'))
    def nginx(binary,config,operation):
        mutations.append(('nginx',operation))
        if operation=='reload':state['reloaded']=True
    monkeypatch.setattr(installer.mount_xunjia,'nginx_run',nginx)
    def http(path,host):
        reads.append(path)
        if path=='/':return 200,b'unchanged-south-bank'
        if path=='/xunjia/':return 200,b'unchanged-business-entry'
        assert path=='/xunjia/upgrade-recovery'
        state['attempts']+=1
        assert state['attempts']<=1000,'Unbounded readiness probes'
        snapshots.append((tuple(mutations),location.read_bytes(),(root/'current').resolve()))
        if scenario=='permanent-404' or scenario=='transient-route' and state['attempts']<=2:
            raise urllib.error.HTTPError('http://isolated.invalid/recovery',404,'old route',{},None)
        if scenario=='permanent-content' or scenario=='transient-route' and state['attempts']==3:
            return 200,b'old worker body'
        return 200,(ROOT/'deploy/upgrade-recovery.html').read_bytes()
    monkeypatch.setattr(installer.mount_xunjia,'http_read',http)
    def health_http(opener,url,*args,**kwargs):
        assert url=='http://127.0.0.1:18771/health'
        build=(root/'current').resolve().name
        if state['reloaded'] and build==BUILD:
            state['health_after']+=1
            if scenario=='permanent-build' or scenario=='transient-build' and state['health_after']<=2:build='c'*64
        health.append(build)
        return io.BytesIO(json.dumps({'ok':True,'service':'xunjia-upgrade-control','prefix':str(case.prefix),'build_id':build}).encode())
    monkeypatch.setattr('urllib.request.OpenerDirector.open',health_http)
    if virtual_time:
        def sleep(seconds):
            state['clock']+=seconds
            assert state['clock']<=60,'Product readiness exceeded its bounded wait budget'
        monkeypatch.setattr(installer,'time',SimpleNamespace(monotonic=lambda:state['clock'],sleep=sleep))
    return SimpleNamespace(case=case,root=root,old=old,previous=previous,before=before,state=state,
        mutations=mutations,reads=reads,snapshots=snapshots,health=health)


def test_nginx_reload_transients_wait_read_only_until_content_and_build_are_current(control_bundle,monkeypatch):
    b=boundary(control_bundle,monkeypatch,'transient-route')
    result=installer.install(b.case.source,b.case.prefix,config_dir=b.case.nginx,unit_dir=b.case.units)
    assert result['status']=='CONTROL_READY'
    assert b.state['attempts']>1 and b.state['clock']>0
    assert b.snapshots and all(snapshot==b.snapshots[0] for snapshot in b.snapshots)
    assert b.mutations.count(('nginx','reload'))==1
    assert sum(row[1]=='restart' for row in b.mutations if row[0]=='/usr/bin/systemctl')==1
    assert b.health[-1]==BUILD and (b.root/'current').resolve().name==BUILD
    assert json.loads((b.root/'activation.json').read_text())['phase']=='COMMITTED'


@pytest.mark.parametrize('scenario',['permanent-404','permanent-content'])
def test_permanent_wrong_route_or_identity_times_out_and_restores_old_control(control_bundle,monkeypatch,scenario):
    b=boundary(control_bundle,monkeypatch,scenario)
    with pytest.raises((installer.DeployError,urllib.error.HTTPError)) as failure:
        installer.install(b.case.source,b.case.prefix,config_dir=b.case.nginx,unit_dir=b.case.units)
    if isinstance(failure.value,urllib.error.HTTPError):assert failure.value.code==404
    assert 1<=b.state['clock']<=60 and b.state['attempts']>1
    assert b.snapshots and all(snapshot==b.snapshots[0] for snapshot in b.snapshots)
    assert {path:path.read_bytes() for path in b.before}==b.before
    assert (b.root/'current').resolve()==b.old and b.state['active']
    assert json.loads((b.root/'installed.json').read_text())==b.previous
    assert b.health[-1]=='a'*64
    assert json.loads((b.root/'activation.json').read_text())['phase']=='ROLLED_BACK'


@pytest.mark.parametrize('scenario',['transient-build','permanent-build'])
def test_wrong_control_identity_fails_closed_without_waiting_for_a_later_good_response(control_bundle,monkeypatch,scenario):
    b=boundary(control_bundle,monkeypatch,scenario)
    with pytest.raises(installer.DeployError,match='CONTROL_HEALTH_IDENTITY_MISMATCH'):
        installer.install(b.case.source,b.case.prefix,config_dir=b.case.nginx,unit_dir=b.case.units)
    # An unexpected service identity is not evidence of nginx's old worker.
    # Preserve the stronger immediate-rejection boundary, including when a
    # later synthetic response could have matched the expected build.
    assert b.state['health_after']==1 and b.state['clock']==0
    assert {path:path.read_bytes() for path in b.before}==b.before
    assert (b.root/'current').resolve()==b.old and b.state['active']
    assert b.health[-1]=='a'*64
    assert json.loads((b.root/'activation.json').read_text())['phase']=='ROLLED_BACK'


def test_worker_waiting_for_nginx_does_not_redownload_or_repeat_apply_or_business_step(control_bundle,installation,monkeypatch,tmp_path):
    from deploy import remote_upgrade as worker
    b=boundary(control_bundle,monkeypatch,'transient-route',prefix=installation.prefix)
    gateway=DownloadGateway(signed(installation.signing,now=__import__('time').time()))
    worker_gateway(monkeypatch,gateway);identity=job(installation)
    phases=[];business_steps=[]
    target=tmp_path/'materialized';target.mkdir();(target/'VERSION.json').write_text(json.dumps({'build_id':BUILD}))
    def apply(stage,base,prefix,*,apply):
        phases.append(apply)
        if apply:
            installer.install(b.case.source,prefix,config_dir=b.case.nginx,unit_dir=b.case.units)
            business_steps.append('one isolated business/DDL boundary after control readiness')
            private_file(installation.app/'VERSION.json',json.dumps({'build_id':BUILD}))
        return {'build_id':BUILD,'bundle':str(target)}
    monkeypatch.setattr(worker,'apply_capsule',apply)
    worker.run(installation.prefix,identity);worker.run(installation.prefix,identity)
    assert installation.store.latest()['state']=='succeeded'
    assert gateway.downloads==1 and phases==[False,True] and len(business_steps)==1
    assert b.state['attempts']==4 and all(snapshot==b.snapshots[0] for snapshot in b.snapshots)

"""Independent control-plane tests with real files, manifests, isolated runtime and APIs.
Systemd/nginx boundaries are simulated; this is not host-service acceptance.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from deploy import install_upgrade_control as installer
from server.upgrade_control import UpgradeControl,UpgradeStore
from tests.release.test_deployment_contract import bundle,manifest,write
from tests.acceptance.test_remote_upgrade_20261030 import signing,private_file

ROOT=Path(__file__).resolve().parents[2]
BUILD='b'*64
JOB='1'*32


@pytest.fixture
def control_bundle(tmp_path,signing):
    source=bundle(tmp_path,BUILD)
    for path in (ROOT/'deploy').iterdir():
        if path.is_file() and path.suffix in ('.py','.html','.conf','.sh','.example'):
            shutil.copyfile(path,source/'deploy'/path.name)
    for path in (ROOT/'relay').rglob('*.py'):
        dest=source/'app/relay'/path.relative_to(ROOT/'relay');dest.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(path,dest)
    for path in (ROOT/'server').glob('*.py'):
        if path.name in ('__init__.py','auth.py') or path.name.startswith('upgrade_'):
            shutil.copyfile(path,source/'app/server'/path.name)
    write(source/'app/server/app.py',"raise AssertionError('BUSINESS_APP_MUST_NOT_IMPORT')\n")
    manifest(source)
    prefix=tmp_path/'site';venv=prefix/'control/venv'
    subprocess.run([sys.executable,'-m','venv','--without-pip',str(venv)],check=True,timeout=30,capture_output=True)
    packages=venv/f'lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages'
    # Reuse installed test dependencies; no wheels/network installation is claimed.
    (packages/'isolated-test-dependencies.pth').write_text(str(Path(sys.prefix)/f'lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages')+'\n')
    private_file(prefix/'control/venv-ready.json',json.dumps({
        'requirements_sha256':hashlib.sha256((source/'requirements.lock').read_bytes()).hexdigest(),
        'base':str((venv/'bin/python').resolve())}))
    private_file(prefix/'config/xunjia.env',"XUNJIA_SSO_SECRET=synthetic-sso\nXUNJIA_AUTH_SECRET=synthetic-session-secret-at-least-32\n")
    private_file(prefix/'config/upgrade-channel.json',json.dumps({'site_id':'synthetic-bank','queue':'xjup_synthetic',
        'public_key':signing.public.decode(),'operators':['*']}))
    write(prefix/'app/VERSION.json','{ broken business version')
    nginx=tmp_path/'nginx'
    write(nginx/'nginx.conf',f'events {{}}\nhttp {{\n include {nginx}/conf.d/*.conf;\n}}\n')
    write(nginx/'conf.d/njcb.conf','server {\n listen 80;\n location /api/ { proxy_pass http://127.0.0.1:8000; }\n}\n')
    units=tmp_path/'units';units.mkdir()
    return SimpleNamespace(source=source,prefix=prefix,nginx=nginx,units=units)


def test_materialized_control_serves_current_sso_without_business_app(control_bundle,tmp_path):
    case=control_bundle;root,runtime=installer.prepare_runtime(case.source,case.prefix,BUILD)
    private_file(root/'installed.json',json.dumps({'build_id':BUILD}))
    script=tmp_path/'exercise.py'
    script.write_text('''import json,sys,importlib.abc
from pathlib import Path
runtime,prefix=map(Path,sys.argv[1:]);sys.path.insert(0,str(runtime))
class BlockBusiness(importlib.abc.MetaPathFinder):
 def find_spec(self,fullname,*args):
  if fullname in ('server.app','server.db','server.negotiation'):raise AssertionError('BUSINESS_IMPORT_FORBIDDEN')
sys.meta_path.insert(0,BlockBusiness())
from deploy.upgrade_daemon import create_app
from server.auth import AuthConfig,AuthService,AuthUser
from server.upgrade_control import UpgradeStore
from fastapi.testclient import TestClient
store=UpgradeStore(prefix/'state/upgrade')
with store.db() as db:db.execute('INSERT INTO job(id,state,owner,created_at,updated_at) VALUES(?,?,?,?,?)',('1'*32,'unknown','operator',1,1))
auth=AuthService(AuthConfig(sso_secret='synthetic-sso',session_secret='synthetic-session-secret-at-least-32', state_dir=str(prefix / "state")))
token=auth.issue_token(AuthUser('operator','Synthetic operator'))
for headers in ({'Authorization':'Bearer '+token},{'X-Auth-Token':token}):
 with TestClient(create_app(prefix,background=False)) as client:
  if 'X-Auth-Token' in headers:
   assert client.get('/api/system/upgrade',headers=headers).status_code==401
   continue
  assert client.get('/health').json()['build_id']=='b'*64
  assert client.get('/api/system/upgrade').status_code==401
  assert client.get('/api/system/upgrade',headers=headers).json()['data']['job']['state']=='unknown'
  assert client.get('/api/system/upgrade/'+ '1'*32+'/diagnostics',headers=headers).status_code==200
  assert client.get('/api/system/upgrade/'+ '1'*32+'/log',headers=headers).status_code==200
  assert client.get('/upgrade-recovery').status_code==200
  saved=client.put('/api/system/upgrade/schedule',headers=headers,json={'enabled':True})
  assert saved.status_code==200 and saved.json()['data']['enabled'] is True
  assert client.post('/api/system/upgrade',headers=headers,json={'command':'unsafe'}).status_code==409
print('STANDALONE_API_OK')
''')
    result=subprocess.run([str(root/'venv/bin/python'),'-I','-B',str(script),str(runtime),str(case.prefix)],
        capture_output=True,text=True,timeout=30)
    assert result.returncode==0,result.stdout+result.stderr
    assert 'STANDALONE_API_OK' in result.stdout
    assert not (runtime/'server/app.py').exists()


@pytest.mark.parametrize('failure',['daemon-reload','enable','restart','health','nginx'])
def test_control_install_failure_restores_previous_controller_and_keeps_business_running(control_bundle,monkeypatch,failure):
    case=control_bundle;root=case.prefix/'control';old=root/'releases'/('a'*64)
    write(old/'deploy/upgrade_daemon.py','# previous isolated controller\n')
    (root/'current').symlink_to(old)
    previous={'build_id':'a'*64,'prefix':str(case.prefix),'unit':installer.UNIT}
    private_file(root/'installed.json',json.dumps(previous))
    private_file(case.units/installer.UNIT,installer.unit_text(case.prefix))
    before_site=(case.nginx/'conf.d/njcb.conf').read_bytes();calls=[];faults=[];health_checks=[]
    service={'active':True}
    import upgrade_supervisor
    def status(unit):
        assert unit==installer.UNIT
        return {'Id':unit,'LoadState':'loaded','FragmentPath':str(case.units/unit),
                'ActiveState':'active' if service['active'] else 'inactive',
                'MainPID':'123' if service['active'] else '0','ControlPID':'0','UnitFileState':'enabled',
                'ExecStart':str(root/'bootstrap.py')}
    monkeypatch.setattr(upgrade_supervisor,'unit_status',status)
    monkeypatch.setattr(upgrade_supervisor,'unit_quiescent',lambda unit,state:state['MainPID']=='0')
    real_run=installer.run
    def run(argv,**kwargs):
        if argv[0]!='/usr/bin/systemctl':return real_run(argv,**kwargs)
        calls.append(argv)
        if argv[1]==failure and not faults:
            faults.append(failure);raise installer.DeployError('SYNTHETIC_CONTROL_INSTALL_FAILURE')
        if argv[1]=='stop':service['active']=False
        if argv[1] in ('start','restart'):service['active']=True
        if argv[1]=='show':return '\n'.join(key+'='+value for key,value in status(installer.UNIT).items())
        return ''
    monkeypatch.setattr(installer,'run',run)
    monkeypatch.setattr(installer,'owns_listener',lambda pid:True)
    def health(prefix,build):
        health_checks.append(build)
        if failure=='health' and build==BUILD:
            faults.append('health');raise installer.DeployError('SYNTHETIC_HEALTH_FAILURE')
        assert service['active'] and (root/'current').resolve().name==build
    monkeypatch.setattr(installer,'probe',health)
    ticks=iter(range(0,1000,40));monkeypatch.setattr(installer.time,'monotonic',lambda:next(ticks))
    monkeypatch.setattr(installer.time,'sleep',lambda *_:None)
    monkeypatch.setattr(installer.mount_xunjia,'running_nginx',lambda _:Path('/synthetic/nginx'))
    def mount(*args,**kwargs):
        faults.append('nginx');raise installer.DeployError('SYNTHETIC_NGINX_FAILURE')
    monkeypatch.setattr(installer.mount_xunjia,'apply',mount)
    with pytest.raises(installer.DeployError):
        installer.install(case.source,case.prefix,config_dir=case.nginx,unit_dir=case.units)
    assert not any('xunjia-agent.service' in arg for argv in calls for arg in argv)
    assert (case.nginx/'conf.d/njcb.conf').read_bytes()==before_site
    assert (root/'current').resolve()==old
    assert json.loads((root/'installed.json').read_text())==previous
    assert failure in faults and service['active']
    assert health_checks[-1]=='a'*64
    assert json.loads((root/'activation.json').read_text())['phase']=='ROLLED_BACK'


def test_real_worker_exit_after_download_claim_recovers_without_consuming_again(control_bundle,tmp_path):
    import uuid
    case=control_bundle;root,runtime=installer.prepare_runtime(case.source,case.prefix,BUILD)
    identity=uuid.uuid4().hex
    private_file(root/'installed.json',json.dumps({'build_id':BUILD}))
    connection=case.prefix/'config/connection.json'
    private_file(case.prefix/'config/auth.yaml','auth:\n  key: synthetic\n  sm4_key: "1234567890123456"\n')
    private_file(connection,json.dumps({'base_url':'https://relay.invalid','auth_file':'auth.yaml'}))
    env=case.prefix/'config/xunjia.env'
    private_file(env,env.read_text()+f'XUNJIA_INSTITUTION_CONFIG={connection}\nXUNJIA_EGRESS_GATEWAY=\n')
    store=UpgradeStore(case.prefix/'state/upgrade')
    with store.db() as db:
        db.execute('INSERT INTO job(id,state,owner,created_at,updated_at) VALUES(?,?,?,?,?)',(identity,'queued','operator',1,1))
    script=tmp_path/'crash-worker.py';marker=tmp_path/'download-attempts'
    script.write_text('''import os,sys,json,socket
from pathlib import Path
runtime,prefix,marker=map(Path,sys.argv[1:4]);identity,phase=sys.argv[4:];sys.path.insert(0,str(runtime))
def denied(*args,**kwargs):raise AssertionError('REAL_NETWORK_FORBIDDEN')
socket.socket.connect=denied
from relay import file_gateway_connection
from deploy import remote_upgrade
from server.upgrade_control import UpgradeControl,UpgradeStore
class Gateway:
 def pending(self):return 1
 def download(self):
  assert phase=='crash','CONSUMED_DOWNLOAD_REPLAYED'
  with marker.open('a') as stream:stream.write('attempt\\n');stream.flush();os.fsync(stream.fileno())
  os._exit(73)
file_gateway_connection.connection_client=lambda *a,**k:Gateway()
if phase=='crash':remote_upgrade.run(prefix,identity)
else:
 from deploy import upgrade_supervisor
 upgrade_supervisor.unit_status=lambda unit:{'Id':unit,'LoadState':'not-found'}
 upgrade_supervisor.unit_quiescent=lambda *args:True
 control=UpgradeControl(prefix);control.resume();remote_upgrade.run(prefix,identity);control.resume()
 result=UpgradeStore(prefix/'state/upgrade').latest()
 assert result['state']=='failed' and result['code']=='UPGRADE_DOWNLOAD_INTERRUPTED_NO_INSTALL'
 print('RECOVERY_WITHOUT_DOWNLOAD_REPLAY_OK')
''')
    command=[str(root/'venv/bin/python'),'-I','-B',str(script),str(runtime),str(case.prefix),str(marker),identity]
    killed=subprocess.run(command+['crash'],text=True,capture_output=True,timeout=30)
    assert killed.returncode==73,killed.stdout+killed.stderr
    assert store.latest()['state']=='downloading' and marker.read_text()=='attempt\n'
    restarted=subprocess.run(command+['recover'],text=True,capture_output=True,timeout=30)
    assert restarted.returncode==0,restarted.stdout+restarted.stderr
    assert 'RECOVERY_WITHOUT_DOWNLOAD_REPLAY_OK' in restarted.stdout
    assert marker.read_text()=='attempt\n' and store.latest()['state']=='failed'
    assert store.latest()['code']=='UPGRADE_DOWNLOAD_INTERRUPTED_NO_INSTALL'


@pytest.mark.parametrize('path',['','/'+JOB+'/diagnostics','/'+JOB+'/log'])
def test_valid_login_keeps_failed_job_evidence_readable_with_broken_channel(control_bundle,path, tmp_path):
    from deploy.upgrade_daemon import create_app
    from server.auth import AuthConfig,AuthService,AuthUser
    from fastapi.testclient import TestClient
    case=control_bundle;store=UpgradeStore(case.prefix/'state/upgrade')
    with store.db() as db:
        db.execute('INSERT INTO job(id,state,owner,created_at,updated_at) VALUES(?,?,?,?,?)',(JOB,'unknown','operator',1,1))
    private_file(case.prefix/'config/upgrade-channel.json','{ malformed channel')
    auth=AuthService(AuthConfig(sso_secret='synthetic-sso',session_secret='synthetic-session-secret-at-least-32', state_dir=str(tmp_path / "state")))
    token=auth.issue_token(AuthUser('operator','Synthetic operator'))
    with TestClient(create_app(case.prefix,background=False)) as client:
        response=client.get('/api/system/upgrade'+path,headers={'Authorization':'Bearer '+token})
    assert response.status_code==200,response.text
    if not path:
        data=response.json()['data']
        assert data['job']['id']==JOB and data['job']['state']=='unknown'
        assert data['can_upgrade'] is False


@pytest.mark.parametrize('existing_controller',[False,True])
@pytest.mark.parametrize('business_http',['healthy','unavailable'])
def test_committed_marker_failure_restores_nginx_routes_before_stopping_new_control(control_bundle,monkeypatch,existing_controller,business_http):
    import upgrade_supervisor
    case=control_bundle;root=case.prefix/'control';service={'active':existing_controller};stopped_routes=[];health=[]
    old=root/'releases'/('a'*64)
    previous={'build_id':'a'*64,'prefix':str(case.prefix),'unit':installer.UNIT}
    if existing_controller:
        write(old/'deploy/upgrade_daemon.py','# synthetic previous controller\n')
        (root/'current').symlink_to(old)
        private_file(root/'installed.json',json.dumps(previous))
        private_file(case.units/installer.UNIT,installer.unit_text(case.prefix))
    location=case.nginx/'xunjia-locations.conf';mapping=case.nginx/'conf.d/xunjia-map.conf'
    location.write_bytes((ROOT/'deploy/nginx-xunjia-locations.conf').read_bytes())
    mapping.write_bytes((ROOT/'deploy/nginx-xunjia-map.conf').read_bytes())
    before={path:path.read_bytes() for path in (location,mapping,case.nginx/'conf.d/njcb.conf')}
    def status(unit):
        assert unit==installer.UNIT
        exists=(case.units/unit).exists()
        return {'Id':unit,'LoadState':'loaded' if exists else 'not-found',
            'FragmentPath':str(case.units/unit) if exists else '',
            'ActiveState':'active' if service['active'] else 'inactive','MainPID':'123' if service['active'] else '0',
            'ControlPID':'0','ExecStart':str(root/'bootstrap.py')}
    monkeypatch.setattr(upgrade_supervisor,'unit_status',status)
    monkeypatch.setattr(upgrade_supervisor,'unit_quiescent',lambda unit,state:state['MainPID']=='0')
    real_run=installer.run
    def run(argv,**kwargs):
        if argv[0]!='/usr/bin/systemctl':return real_run(argv,**kwargs)
        if argv[1]=='stop':
            stopped_routes.append(location.read_bytes()==before[location]);service['active']=False
        if argv[1] in ('start','restart'):service['active']=True
        if argv[1]=='show':return '\n'.join(k+'='+v for k,v in status(installer.UNIT).items())
        return ''
    monkeypatch.setattr(installer,'run',run)
    monkeypatch.setattr(installer,'owns_listener',lambda _:service['active'])
    def probe(prefix,build):
        assert service['active'] and (root/'current').resolve().name==build
        health.append(build)
    monkeypatch.setattr(installer,'probe',probe)
    monkeypatch.setattr(installer.mount_xunjia,'running_nginx',lambda _:Path('/synthetic/nginx'))
    monkeypatch.setattr(installer.mount_xunjia,'nginx_run',lambda *a:None)
    original=installer.atomic_json;injected=[]
    def http(path,host):
        if business_http=='unavailable' and injected and path in ('/','/xunjia/'):
            raise OSError('synthetic old business or south-bank HTTP unavailable')
        return 200,b'south-bank' if path=='/' else (ROOT/'deploy/upgrade-recovery.html').read_bytes()
    monkeypatch.setattr(installer.mount_xunjia,'http_read',http)
    def atomic(path,value):
        if path==root/'activation.json' and value.get('phase')=='COMMITTED':
            injected.append(True);raise OSError('synthetic final journal fsync failure')
        return original(path,value)
    monkeypatch.setattr(installer,'atomic_json',atomic)
    with pytest.raises(Exception):installer.install(case.source,case.prefix,config_dir=case.nginx,unit_dir=case.units)
    assert injected==[True]
    assert {path:path.read_bytes() for path in before}==before
    assert stopped_routes and all(stopped_routes), 'Routes must not point at control after it is stopped'
    journal=json.loads((root/'activation.json').read_text())
    assert journal['phase']=='ROLLED_BACK'
    if business_http=='unavailable':
        assert journal['nginx']['http_recovery']=={'/':'unavailable','/xunjia/':'unavailable'}
    if existing_controller:
        assert service['active'] and (root/'current').resolve()==old
        assert json.loads((root/'installed.json').read_text())==previous and health[-1]=='a'*64
    else:
        assert not service['active'] and not (root/'current').exists()


def test_control_retention_remains_importable_after_consumed_source_bundle_is_pruned(control_bundle,tmp_path):
    import time
    from server.upgrade_retention import register_artifact,SECONDS
    case=control_bundle;store=UpgradeStore(case.prefix/'state/upgrade')
    consumed=store.root/'bundles/xunjia-update-consumed';consumed.parent.mkdir(parents=True)
    case.source.rename(consumed)
    root,runtime=installer.prepare_runtime(consumed,case.prefix,BUILD)
    private_file(root/'installed.json',json.dumps({'build_id':BUILD}))
    (root/'current').symlink_to(runtime)
    active=case.prefix/'releases/active';write(active/'app/VERSION.json',json.dumps({'build_id':'a'*64}))
    write(active/'RELEASE.json',json.dumps({'build_id':'a'*64,'previous':None}))
    (case.prefix/'current').symlink_to(active)
    stamp=time.time()-SECONDS-86400
    for path in list(consumed.rglob('*'))+[consumed]:os.utime(path,(stamp,stamp))
    register_artifact(store,consumed,'bundle')
    script=tmp_path/'retention-runtime.py'
    script.write_text('''import sys,json
from pathlib import Path
runtime,prefix,consumed=map(Path,sys.argv[1:]);sys.path.insert(0,str(runtime))
from server.upgrade_control import UpgradeControl
from server import upgrade_retention
OriginalPath=Path
upgrade_retention.LEGACY_DIRECTORIES=()
def isolated_path(value,*parts):
 if str(value) in ('/root','/home/Xunjia-new-20261026'):return prefix/'empty-external-discovery'
 return OriginalPath(value,*parts)
upgrade_retention.Path=isolated_path
control=UpgradeControl(prefix);control.maintain()
assert not consumed.exists()
assert (prefix/'control/current/deploy/upgrade_daemon.py').is_file()
from deploy.upgrade_daemon import create_app
from fastapi.testclient import TestClient
with TestClient(create_app(prefix,background=False)) as client:assert client.get('/health').json()['build_id']=='b'*64
assert control.store().get('retention')['removed']>=1
print('CONTROL_SURVIVES_SOURCE_PRUNING')
''')
    result=subprocess.run([str(root/'venv/bin/python'),'-I','-B',str(script),str(runtime),str(case.prefix),str(consumed)],
        capture_output=True,text=True,timeout=30)
    assert result.returncode==0,result.stdout+result.stderr
    assert 'CONTROL_SURVIVES_SOURCE_PRUNING' in result.stdout


@pytest.mark.parametrize('interruption',['process-exit','prior-boot'])
def test_fixed_bootstrap_recovers_after_installer_exit_without_importing_broken_candidate(control_bundle,tmp_path,monkeypatch,interruption):
    import multiprocessing
    import signal
    import time
    import upgrade_supervisor
    case=control_bundle;root=case.prefix/'control';old=root/'releases'/('a'*64)
    old_marker=tmp_path/'old-control-started';bad_marker=tmp_path/'bad-control-imported';ready=tmp_path/'old-health-ready'
    health_attempt=tmp_path/'old-health-attempt'
    write(old/'deploy/upgrade_daemon.py',f'''import os,json,pathlib
from http.server import BaseHTTPRequestHandler,HTTPServer
class Handler(BaseHTTPRequestHandler):
 def do_GET(self):
  pathlib.Path({str(health_attempt)!r}).write_text('ready' if pathlib.Path({str(ready)!r}).exists() else 'not-ready')
  self.send_response(200 if pathlib.Path({str(ready)!r}).exists() else 503);self.end_headers()
  self.wfile.write(json.dumps({{'service':'xunjia-upgrade-control','prefix':{str(case.prefix)!r},'build_id':'a'*64}}).encode())
 def log_message(self,*args):pass
server=HTTPServer(('127.0.0.1',0),Handler)
pathlib.Path({str(old_marker)!r}).write_text(json.dumps({{'pid':os.getpid(),'port':server.server_port}}))
server.serve_forever()
''')
    (root/'current').symlink_to(old)
    previous={'build_id':'a'*64,'prefix':str(case.prefix),'unit':installer.UNIT}
    private_file(root/'installed.json',json.dumps(previous))
    private_file(case.units/installer.UNIT,installer.unit_text(case.prefix))
    monkeypatch.setattr(upgrade_supervisor,'unit_status',lambda unit:{'Id':unit,'LoadState':'loaded',
        'FragmentPath':str(case.units/unit),'ActiveState':'active','UnitFileState':'enabled'})
    original=installer.run
    def crash_after_old_control_was_stopped(argv,**kwargs):
        if argv[0]!='/usr/bin/systemctl':return original(argv,**kwargs)
        if argv[1]=='restart':
            candidate=root/'current/deploy/upgrade_daemon.py'
            candidate.write_text(f"import pathlib\npathlib.Path({str(bad_marker)!r}).write_text('wrong candidate imported')\nraise RuntimeError('synthetic broken candidate')\n")
            os._exit(73)
        return ''
    monkeypatch.setattr(installer,'run',crash_after_old_control_was_stopped)
    child=multiprocessing.get_context('fork').Process(target=installer.install,args=(case.source,case.prefix),
        kwargs={'config_dir':case.nginx,'unit_dir':case.units})
    child.start();child.join(20)
    if child.is_alive():child.terminate();child.join(5);pytest.fail('Owned installer did not reach crash point')
    assert child.exitcode==73
    assert (root/'current').resolve().name==BUILD
    assert json.loads((root/'activation.json').read_text())['phase'] not in ('COMMITTED','ROLLED_BACK')
    if interruption=='prior-boot':
        import control_bootstrap
        record=json.loads((root/'activation.json').read_text())
        record['owner']={**control_bootstrap.owner_identity(),'boot':'synthetic-prior-host-boot'}
        private_file(root/'activation.json',json.dumps(record))
    bootstrap=root/'bootstrap.py'
    assert bootstrap.is_file() and not bootstrap.is_relative_to(root/'releases')
    driver=tmp_path/'bootstrap-driver.py'
    driver.write_text('''import sys,json,runpy,urllib.request
from pathlib import Path
bootstrap,prefix,marker=sys.argv[1:]
original=urllib.request.OpenerDirector.open
def isolated_health(self,url,*args,**kwargs):
 assert url=='http://127.0.0.1:18771/health'
 port=json.loads(Path(marker).read_text())['port']
 return original(self,'http://127.0.0.1:'+str(port)+'/health',*args,**kwargs)
urllib.request.OpenerDirector.open=isolated_health
sys.argv=[bootstrap,'--prefix',prefix]
runpy.run_path(bootstrap,run_name='__main__')
''')
    log=(tmp_path/'bootstrap.log').open('w')
    process=subprocess.Popen([str(root/'venv/bin/python'),'-I','-B',str(driver),str(bootstrap),str(case.prefix),str(old_marker)],stdout=log,stderr=log)
    try:
        deadline=time.monotonic()+15
        while not old_marker.exists():
            if process.poll() is not None:pytest.fail('Fixed bootstrap exited before recovering old control')
            if time.monotonic()>deadline:pytest.fail('Fixed bootstrap did not restore its previous controller')
            time.sleep(.05)
        old_pid=json.loads(old_marker.read_text())['pid']
        assert not bad_marker.exists()
        assert (root/'current').resolve()==old
        assert json.loads((root/'installed.json').read_text())==previous
        deadline=time.monotonic()+10
        while not health_attempt.exists():
            if time.monotonic()>deadline:pytest.fail('Bootstrap never queried the recovered controller health')
            time.sleep(.05)
        assert health_attempt.read_text()=='not-ready'
        pending=json.loads((root/'activation.json').read_text())
        assert pending['phase']=='RESTORED_PENDING_HEALTH' and pending['control_health']=='unverified'
        ready.touch()
        deadline=time.monotonic()+10
        while json.loads((root/'activation.json').read_text())['phase']!='ROLLED_BACK':
            if time.monotonic()>deadline:pytest.fail('Old controller health was never verified')
            time.sleep(.05)
        assert json.loads((root/'activation.json').read_text())['control_health']=='ready'
    finally:
        process.send_signal(signal.SIGINT)
        process.wait(timeout=15);log.close()
    assert not Path('/proc',str(old_pid)).exists(),'Owned recovered control child was not cleaned up'

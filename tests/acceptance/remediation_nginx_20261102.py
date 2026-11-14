"""Explicit real-nginx gate in a newly owned network-isolated container.
The HTTP upstreams are synthetic; no host port or host nginx config is touched.
"""
import json
from pathlib import Path
import subprocess
import time
import uuid

import pytest
from deploy import mount_xunjia as mount

ROOT=Path(__file__).resolve().parents[2]


def run(argv,**kwargs):
    return subprocess.run(argv,check=True,text=True,capture_output=True,timeout=30,**kwargs)


@pytest.mark.parametrize('fail_after_reload',[False,True])
@pytest.mark.parametrize('business_status',[502,503])
def test_real_nginx_keeps_old_routes_and_rolls_back_failed_control_mount(tmp_path,fail_after_reload,business_status):
    config=tmp_path/'nginx';conf=config/'conf.d';conf.mkdir(parents=True)
    business="server {listen 18770; location / {return 503 'business-unavailable';}}" if business_status==503 else ''
    (config/'nginx.conf').write_text(f'''pid /tmp/xj-remediation-nginx.pid;
error_log /dev/stderr;
events {{}}
http {{
 access_log off;
 include {conf}/*.conf;
 server {{listen 8000; location / {{return 200 'south-bank-preserved';}}}}
 {business}
 server {{listen 18771;
  location = /api/system/upgrade {{return 200 '{{"ok":true,"service":"isolated-control"}}';}}
  location = /upgrade-recovery {{alias {ROOT}/deploy/upgrade-recovery.html;}}
 }}
}}
''')
    site=conf/'njcb.conf'
    site.write_text(f'''server {{
 listen 80;
 include {config}/xunjia-locations.conf;
 location / {{proxy_pass http://127.0.0.1:8000;}}
}}
''')
    (config/'xunjia-locations.conf').write_bytes((ROOT/'deploy/nginx-xunjia-locations.legacy.conf').read_bytes())
    (conf/'xunjia-map.conf').write_bytes((ROOT/'deploy/nginx-xunjia-map.conf').read_bytes())
    before={p:p.read_bytes() for p in (site,config/'xunjia-locations.conf',conf/'xunjia-map.conf')}
    name='xj-remediation-nginx-'+uuid.uuid4().hex[:12]
    cid=run(['docker','run','-d','--name',name,'--label','audit=xunjia-remediation-nginx-20261102',
        '--network','none','--mount',f'type=bind,src={tmp_path},dst={tmp_path},readonly',
        '--mount',f'type=bind,src={ROOT}/deploy/upgrade-recovery.html,dst={ROOT}/deploy/upgrade-recovery.html,readonly',
        '--entrypoint','nginx','nginx:latest','-c',str(config/'nginx.conf'),'-g','daemon off;']).stdout.strip()
    (tmp_path/'resource.json').write_text(json.dumps({'container_id':cid,'name':name,'host_ports':[]}))
    def http(path):
        result=run(['docker','exec',cid,'curl','--silent','--show-error','--max-time','3','-w',r'\n%{http_code}',
            'http://127.0.0.1'+path]).stdout
        body,code=result.rsplit('\n',1)
        return int(code),body
    def wait_status(path,expected):
        deadline=time.monotonic()+10;last=None
        while time.monotonic()<deadline:
            try:
                last=http(path)
                if last[0]==expected:return last
            except subprocess.CalledProcessError:pass
            time.sleep(.1)  # Wait for nginx readiness/graceful worker replacement only.
        raise AssertionError((path,expected,last))
    commands=[]
    def runner(operation):
        commands.append(operation)
        command=['docker','exec',cid,'nginx','-c',str(config/'nginx.conf')]
        run(command+(['-t'] if operation=='test' else ['-s','reload']))
    def check(phase):
        assert wait_status('/',200)[1]=='south-bank-preserved'
        if phase=='after':
            assert json.loads(wait_status('/xunjia/api/system/upgrade',200)[1])['service']=='isolated-control'
            assert wait_status('/xunjia/upgrade-recovery',200)[1]==(ROOT/'deploy/upgrade-recovery.html').read_text()
            assert wait_status('/xunjia/',200)[1]==(ROOT/'deploy/upgrade-recovery.html').read_text()
            assert wait_status('/xunjia/api/business',business_status)[0]==business_status
            assert wait_status('/xunjia/other',business_status)[0]==business_status
            if fail_after_reload:raise mount.MountError('SYNTHETIC_AFTER_RELOAD_FAILURE')
    try:
        assert wait_status('/xunjia/api/system/upgrade',business_status)[0]==business_status
        if fail_after_reload:
            with pytest.raises(mount.MountError,match='SYNTHETIC_AFTER_RELOAD_FAILURE'):
                mount.apply(config,ROOT/'deploy',tmp_path/'backups',runner,check)
            assert {p:p.read_bytes() for p in before}==before
            assert wait_status('/xunjia/api/system/upgrade',business_status)[0]==business_status
            assert commands.count('reload')==2
        else:
            assert mount.apply(config,ROOT/'deploy',tmp_path/'backups',runner,check)['status']=='XUNJIA_MOUNT_READY'
            assert json.loads(wait_status('/xunjia/api/system/upgrade',200)[1])['ok']
        assert wait_status('/',200)[1]=='south-bank-preserved'
    finally:
        run(['docker','stop','--timeout','5',cid]);run(['docker','rm',cid])

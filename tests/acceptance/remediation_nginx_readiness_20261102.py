"""Real graceful nginx reload; the installer itself must wait for serving workers.
Only a newly owned network=none container is signalled. No host port or service.
"""
import io
import json
import os
from pathlib import Path
import subprocess
import time
import urllib.error
import uuid

from tests.acceptance.test_upgrade_nginx_readiness_20261102 import boundary,control_bundle,signing,installer,ROOT,BUILD


def test_product_waits_for_real_nginx_master_handoff_without_reloading_twice(control_bundle,monkeypatch,tmp_path):
    b=boundary(control_bundle,monkeypatch,'real',virtual_time=False);case=b.case
    original_mode=tmp_path.stat().st_mode&0o777
    tmp_path.chmod(0o755)  # Only synthetic fixture paths; nginx's worker must traverse the mounted HTML directory.
    config=case.nginx;conf=config/'conf.d'
    (config/'nginx.conf').write_text(f'''pid /tmp/xj-readiness-nginx.pid;
error_log /dev/stderr;
events {{}}
http {{
 access_log off;
 include {conf}/*.conf;
 server {{listen 8000; location / {{return 200 'preserved-south-bank';}}}}
 server {{listen 18770; location = / {{return 200 'old-business-entry';}} location / {{return 404 'old-business-route';}}}}
 server {{listen 18771;
  location = /health {{return 200 '{{"ok":true,"service":"xunjia-upgrade-control","prefix":"{case.prefix}","build_id":"{BUILD}"}}';}}
  location = /upgrade-recovery {{alias {case.source}/deploy/upgrade-recovery.html;}}
 }}
}}
''')
    (conf/'njcb.conf').write_text(f'server {{\n listen 80;\n include {config}/xunjia-locations.conf;\n location / {{proxy_pass http://127.0.0.1:8000;}}\n}}\n')
    name='xj-nginx-readiness-'+uuid.uuid4().hex[:12]
    def run(argv,**kwargs):return subprocess.run(argv,check=True,text=True,capture_output=True,timeout=30,**kwargs)
    cid=run(['docker','run','-d','--name',name,'--label','audit=xunjia-nginx-readiness-20261102','--network','none',
        '--mount',f'type=bind,src={tmp_path},dst={tmp_path},readonly','--entrypoint','nginx','nginx:latest',
        '-c',str(config/'nginx.conf'),'-g','daemon off;']).stdout.strip()
    (tmp_path/'resource.json').write_text(json.dumps({'container_id':cid,'name':name,'host_ports':[]}))
    held=[False];reloads=[];responses=[];mutations=[];errors=[]
    actual_activate=installer.activate
    def observe_activation(*args,**kwargs):
        try:return actual_activate(*args,**kwargs)
        except BaseException as exc:
            errors.append({'type':type(exc).__name__,'code':str(exc)});raise
    monkeypatch.setattr(installer,'activate',observe_activation)
    def request(path,port=80):
        raw=run(['docker','exec',cid,'curl','--silent','--show-error','--max-time','3','-w',r'\n%{http_code}',f'http://127.0.0.1:{port}'+path]).stdout
        body,code=raw.rsplit('\n',1);return int(code),body.encode()
    def nginx(binary,main,operation):
        mutations.append(operation)
        if operation=='reload':
            reloads.append(time.monotonic())
            if len(reloads)==1:
                # Hold only this container's nginx master, while its existing
                # workers continue serving. The real reload command still runs
                # and returns after signalling, before workers can hand off.
                run(['docker','kill','--signal=STOP',cid]);held[0]=True
        run(['docker','exec',cid,'nginx','-c',str(main),*(['-t'] if operation=='test' else ['-s','reload'])])
    def http(path,host):
        code,body=request(path)
        if path=='/xunjia/upgrade-recovery':
            responses.append({'status':code,'body_matches':body==(ROOT/'deploy/upgrade-recovery.html').read_bytes(),
                'after_reload_ms':(time.monotonic()-reloads[0])*1000,'mutations':list(mutations)})
            if code==404 and sum(item['status']==404 for item in responses)==2:
                run(['docker','kill','--signal=CONT',cid]);held[0]=False
        if code>=400:raise urllib.error.HTTPError(path,code,'actual owned nginx response',{},io.BytesIO(body))
        return code,body
    def health_http(opener,url,*args,**kwargs):
        assert url=='http://127.0.0.1:18771/health'
        code,body=request('/health',18771);assert code==200
        return io.BytesIO(body)
    try:
        # Establish fixture startup before invoking the product; this loop is
        # never used for post-reload readiness or to wrap/retry install().
        deadline=time.monotonic()+10
        while True:
            try:
                assert request('/')[0]==200;break
            except subprocess.CalledProcessError:
                if time.monotonic()>deadline:raise
                time.sleep(.05)
        assert request('/xunjia/upgrade-recovery')[0]==404
        monkeypatch.setattr(installer.mount_xunjia,'nginx_run',nginx)
        monkeypatch.setattr(installer.mount_xunjia,'http_read',http)
        monkeypatch.setattr('urllib.request.OpenerDirector.open',health_http)
        result=installer.install(case.source,case.prefix,config_dir=config,unit_dir=case.units)
        assert result['status']=='CONTROL_READY'
        assert [item['status'] for item in responses[:2]]==[404,404]
        assert responses[-1]['status']==200 and responses[-1]['body_matches']
        assert len(reloads)==1 and all(item['mutations']==responses[0]['mutations'] for item in responses)
        assert request('/')[1]==b'preserved-south-bank'
        assert json.loads((b.root/'activation.json').read_text())['phase']=='COMMITTED'
        (tmp_path/'readiness-result.json').write_text(json.dumps({'passed':True,'responses':responses,'reload_count':len(reloads),'product_own_wait':True},indent=2))
        print(json.dumps({'passed':True,'responses':responses,'reload_count':len(reloads),'product_own_wait':True}))
    finally:
        if held[0]:run(['docker','kill','--signal=CONT',cid])
        logs=run(['docker','logs',cid]);(tmp_path/'native-nginx.log').write_text(logs.stdout+logs.stderr)
        observations={'responses':responses,'mutations':mutations,'errors':errors}
        (tmp_path/'observations.json').write_text(json.dumps(observations,indent=2))
        print(json.dumps({'native_nginx_observations':observations}))
        run(['docker','stop','--timeout','5',cid]);run(['docker','rm',cid])
        tmp_path.chmod(original_mode)
